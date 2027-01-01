"""What works for somebody later asks for the rights they have then."""

import uuid
from unittest.mock import patch

from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse
from django_celery_beat.models import IntervalSchedule, PeriodicTask
from rest_framework.test import APIClient
from walls import barriers
from walls.models import AuditEvent

from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.annotations.models import (
    TOKEN_LABEL,
    Annotation,
    AnnotationLabel,
    AuthorityFrontier,
    Relationship,
)
from opencontractserver.constants.permissioning import CREDENTIAL_CHANGED
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import (
    PendingCorpusImport,
    PendingDocumentAnnotations,
)
from opencontractserver.enrichment.services.crawl_authorities_service import (
    CrawlAuthoritiesService,
)
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.shared.services.authorization.policies import allowed
from opencontractserver.shared.services.base import BaseService
from opencontractserver.tasks.agent_tasks import generate_agent_response
from opencontractserver.tasks.corpus_tasks import discover_selected_authorities
from opencontractserver.tasks.doc_tasks import (
    IMPORT_REFUSED,
    _remap_one_pending_row,
    finalize_corpus_import_relationships,
    remap_pending_annotations,
)
from opencontractserver.tests.permissioning.test_private_names import NamesTestCase
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)
from opencontractserver.worker_uploads.models import CorpusAccessToken, WorkerAccount
from opencontractserver.worker_uploads.services import CorpusAccessTokenService


class DeferredImportTests(NamesTestCase):
    """The annotations of an import are written when the parser is done."""

    def setUp(self):
        grant(self.colleague, self.corpus, [P.CRUD])
        self.run_id = uuid.uuid4()
        self.label = AnnotationLabel.objects.create(
            text="Risk", label_type=TOKEN_LABEL, creator=self.owner
        )
        self.corpus.ensure_label_and_labelset(
            label_text="Risk", creator_id=self.owner.pk, label_type=TOKEN_LABEL
        )
        self.document.txt_extract_file.save("text.txt", self.text("The tenant pays."))

    @staticmethod
    def text(content):
        from django.core.files.base import ContentFile

        return ContentFile(content.encode())

    def remap(self):
        pending = PendingDocumentAnnotations.objects.create(
            document=self.document,
            corpus=self.corpus,
            creator=self.colleague,
            ingestion_run_id=self.run_id,
            payload={"doc_labels": ["Lease"], "annotations": []},
        )
        remap_pending_annotations(doc_id=self.document.pk)
        pending.refresh_from_db()
        return pending

    def finalize(self):
        ends = [
            Annotation.objects.create(
                document=self.document,
                corpus=self.corpus,
                creator=self.colleague,
                raw_text=text,
            )
            for text in ("tenant", "pays")
        ]
        PendingDocumentAnnotations.objects.create(
            document=self.document,
            corpus=self.corpus,
            creator=self.colleague,
            ingestion_run_id=self.run_id,
            payload={},
            id_map={"1": ends[0].pk, "2": ends[1].pk},
            status=PendingDocumentAnnotations.Status.DONE,
        )
        self.corpus.ensure_label_and_labelset(
            label_text="duty",
            creator_id=self.owner.pk,
            label_type="RELATIONSHIP_LABEL",
        )
        row = PendingCorpusImport.objects.create(
            import_run_id=self.run_id,
            corpus=self.corpus,
            creator=self.colleague,
            expected_doc_count=1,
            status=PendingCorpusImport.Status.FINALIZING,
            relationships_payload=[
                {
                    "id": "r",
                    "relationshipLabel": "duty",
                    "source_annotation_ids": ["1"],
                    "target_annotation_ids": ["2"],
                    "structural": False,
                }
            ],
        )
        finalize_corpus_import_relationships(str(self.run_id))
        row.refresh_from_db()
        return row

    def losses(self):
        """How somebody comes to have no say in the corpus while a job waits."""

        def switch_off():
            User.objects.filter(pk=self.colleague.pk).update(is_active=False)

        return {
            "no grant": lambda: grant(self.colleague, self.corpus, []),
            "read only": lambda: grant(self.colleague, self.corpus, [P.READ]),
            "deactivated": switch_off,
            "walled off": lambda: barriers.screen("S", [self.colleague], [self.corpus]),
        }

    def test_annotations(self):
        for reason, lose in self.losses().items():
            with self.subTest(reason), override_settings(WALLS_ENFORCE_WALLS=True):
                self.setUp()
                lose()
                pending = self.remap()
                self.assertEqual(pending.status, "failed")
                self.assertEqual(pending.report, [{"error": IMPORT_REFUSED}])
                self.assertFalse(Annotation.objects.exists())
                User.objects.filter(pk=self.colleague.pk).update(is_active=True)
                self.colleague.refresh_from_db()

    def test_relationships(self):
        self.assertEqual(self.finalize().status, PendingCorpusImport.Status.DONE)
        self.assertEqual(Relationship.objects.count(), 1)
        Relationship.objects.all().delete()
        for reason, lose in self.losses().items():
            with self.subTest(reason), override_settings(WALLS_ENFORCE_WALLS=True):
                self.setUp()
                lose()
                row = self.finalize()
                self.assertEqual(row.status, PendingCorpusImport.Status.FAILED)
                self.assertEqual(row.report, {"error": IMPORT_REFUSED})
                self.assertFalse(Relationship.objects.exists())
                User.objects.filter(pk=self.colleague.pk).update(is_active=True)
                self.colleague.refresh_from_db()

    def test_a_second_delivery_does_not_undo_a_finished_import(self):
        """Although the importer has left since."""
        self.corpus.ensure_label_and_labelset(
            label_text="Lease", creator_id=self.owner.pk, label_type="DOC_TYPE_LABEL"
        )
        self.assertEqual(self.finalize().status, PendingCorpusImport.Status.DONE)
        pending = self.remap()
        self.assertEqual(pending.status, "done")
        seen_before = PendingDocumentAnnotations.objects.get(pk=pending.pk)
        seen_before.status = PendingDocumentAnnotations.Status.PENDING
        self.losses()["deactivated"]()
        answer = _remap_one_pending_row(seen_before, self.document, {})
        self.assertIn("skipped", answer)
        self.assertIn("skipped", finalize_corpus_import_relationships(str(self.run_id)))
        pending.refresh_from_db()
        self.assertEqual(pending.status, "done")
        whole = PendingCorpusImport.objects.get(import_run_id=self.run_id)
        self.assertEqual(whole.status, PendingCorpusImport.Status.DONE)

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_with_the_labels_that_the_importer_may_use(self):
        kinds = {"Lease": "DOC_TYPE_LABEL", "duty": "RELATIONSHIP_LABEL"}
        labels = [
            self.corpus.ensure_label_and_labelset(
                label_text=text, creator_id=self.owner.pk, label_type=kind
            )
            for text, kind in kinds.items()
        ]
        wall = barriers.screen("Labels", [self.colleague], labels)
        pending = self.remap()
        self.assertEqual(pending.status, "failed")
        self.assertIn("'Lease' not found", pending.report[0]["reason"])
        self.assertFalse(Annotation.objects.exists())
        self.assertEqual(self.finalize().status, PendingCorpusImport.Status.DONE)
        self.assertFalse(Relationship.objects.exists())

        wall.delete()
        PendingCorpusImport.objects.all().delete()
        self.assertEqual(self.remap().status, "done")
        self.assertEqual(self.finalize().status, PendingCorpusImport.Status.DONE)
        self.assertEqual(Relationship.objects.count(), 1)

    def test_whoever_still_may_gets_them(self):
        self.corpus.ensure_label_and_labelset(
            label_text="Lease", creator_id=self.owner.pk, label_type="DOC_TYPE_LABEL"
        )
        self.assertEqual(self.remap().status, "done")
        self.assertEqual(Annotation.objects.get().creator, self.colleague)


class DiscoveryJobTests(TestCase):
    def test_it_runs_for_whoever_still_administers_the_registry(self):
        root = User.objects.create_superuser("root", password="x")
        row = AuthorityFrontier.objects.create(canonical_key="usc:1")
        with patch.object(
            CrawlAuthoritiesService, "discover_selected", return_value={"processed": 1}
        ) as discover:

            def run():
                return discover_selected_authorities(
                    frontier_ids=[row.pk], creator_id=root.pk
                )

            self.assertEqual(run(), {"processed": 1})
            for change in ({"is_superuser": False}, {"is_active": False}):
                with self.subTest(change):
                    User.objects.filter(pk=root.pk).update(
                        **{"is_superuser": True, "is_active": True, **change}
                    )
                    self.assertEqual(run()["processed"], 0)
            root.delete()
            self.assertEqual(run()["processed"], 0)
            self.assertEqual(discover.call_count, 1)


class AgentAnswerTests(NamesTestCase):
    def test_an_agent_that_was_switched_off_does_not_answer(self):
        """Also not to its manager, who still sees it."""
        thread = Conversation.objects.create(
            title="Rent",
            chat_with_corpus=self.corpus,
            conversation_type=ConversationTypeChoices.THREAD,
            creator=self.owner,
        )
        message = ChatMessage.objects.create(
            conversation=thread, msg_type="HUMAN", content="@agent?", creator=self.owner
        )
        agent = AgentConfiguration.objects.create(
            name="Clerk",
            scope="CORPUS",
            corpus=self.corpus,
            system_instructions="x",
            is_active=False,
            creator=self.owner,
        )
        self.assertTrue(agent.user_can(self.owner, P.READ))
        answer = generate_agent_response(message.pk, agent.pk, self.owner.pk)
        self.assertEqual(answer["status"], "error")
        self.assertEqual(thread.chat_messages.count(), 1)


class UploadTokenTests(NamesTestCase):
    """A token works for as long as whoever issued it could issue it."""

    def setUp(self):
        self.root = User.objects.create_superuser("root", password="x")
        self.account = WorkerAccount.create_with_user(name="scanner", creator=self.root)

    def issue(self, user) -> tuple[CorpusAccessToken, str]:
        result = CorpusAccessTokenService.create_token(
            user, worker_account_id=self.account.pk, corpus_id=self.corpus.pk
        )
        assert result.value is not None, result.error
        return result.value

    def works(self, token, key) -> bool:
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"WorkerKey {key}")
        response = client.get(reverse("worker_uploads:list"))
        loaded = CorpusAccessToken.objects.get(pk=token.pk)
        self.assertEqual(response.status_code == 200, loaded.is_valid)
        return loaded.is_valid

    def test_a_superuser_who_is_none_any_more(self):
        token = self.issue(self.root)
        self.assertTrue(self.works(*token))
        for change in ({"is_superuser": False}, {"is_active": False}):
            with self.subTest(change):
                accounts = User.objects.filter(pk=self.root.pk)
                accounts.update(**change)
                self.assertFalse(self.works(*token))
                accounts.update(is_superuser=True, is_active=True)
                self.assertTrue(self.works(*token))

    def test_an_owner_who_owns_the_corpus_no_more(self):
        token = self.issue(self.owner)
        Corpus.objects.filter(pk=self.corpus.pk).update(creator=self.colleague)
        self.assertFalse(self.works(*token))

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_wall_stops_it_and_a_legal_hold_does_not(self):
        token = self.issue(self.owner)
        barriers.hold("Kept", [self.corpus], ["corpuses.update_corpus"])
        self.assertTrue(self.works(*token))
        barriers.screen("Conflict", [self.owner], [self.corpus])
        self.assertFalse(self.works(*token))

    def test_an_issuer_whose_account_is_deleted(self):
        """The token says no more who that was, so it is revoked, and not taken for one
        from before."""
        token = self.issue(self.root)
        others = self.issue(self.owner)
        self.root.delete()
        self.assertFalse(self.works(*token))
        self.assertTrue(self.works(*others))
        entries = AuditEvent.objects.filter(
            action=CREDENTIAL_CHANGED, object_pk=str(token[0].pk)
        )
        self.assertEqual(entries.latest("pk").detail["event"], "deactivated")

    def test_a_token_from_before_the_issuer_was_kept(self):
        token = self.issue(self.owner)
        CorpusAccessToken.objects.update(issued_by=None)
        self.assertTrue(self.works(*token))


class ExtractEvidenceTests(NamesTestCase):
    """What an extract quotes is as private as the extract, whoever set it off."""

    def test_the_uploader_of_a_document(self):
        grant(self.colleague, self.corpus, [P.CRUD])
        grant(self.colleague, self.document, [P.CRUD])
        fieldset = Fieldset.objects.create(name="Terms", creator=self.owner)
        extract = Extract.objects.create(
            name="Review", corpus=self.corpus, fieldset=fieldset, creator=self.owner
        )
        column = Column.objects.create(
            name="Rent", fieldset=fieldset, output_type="str", creator=self.owner
        )
        cell = Datacell.objects.create(
            extract=extract,
            column=column,
            document=self.document,
            data_definition="str",
            creator=self.colleague,
        )
        quoted = Annotation.objects.create(
            document=self.document,
            corpus=self.corpus,
            created_by_extract=extract,
            is_grounding_source=True,
            raw_text="100",
            creator=self.colleague,
        )
        cell.sources.add(quoted)

        def seen(user):
            rows = Annotation.objects.filter(pk=quoted.pk)
            found = {
                quoted.user_can(user, P.READ),
                BaseService.filter_visible_qs(rows, user).exists(),
                BaseService.filter_retrievable(
                    Annotation, user, corpus_id=self.corpus.pk
                )
                .filter(pk=quoted.pk)
                .exists(),
            }
            changes = {
                quoted.user_can(user, P.UPDATE),
                allowed(rows, user, P.UPDATE).exists(),
            }
            return found, changes

        self.assertEqual(seen(self.owner), ({True}, {True}))
        self.assertEqual(seen(self.colleague), ({False}, {False}))
        grant(self.colleague, extract, [P.READ])
        self.assertEqual(seen(self.colleague), ({True}, {False}))


class ScheduledTaskPagesTests(TestCase):
    """The admin pages for what runs, and for who uploads, are for superusers."""

    def test_no_permission_opens_them(self):
        staff = User.objects.create_user("helpdesk", password="x", is_staff=True)
        apps = ("django_celery_beat", "worker_uploads")
        staff.user_permissions.set(
            Permission.objects.filter(content_type__app_label__in=apps)
        )
        root = User.objects.create_superuser("root", password="x")
        every = IntervalSchedule.objects.create(every=1, period="days")
        task = PeriodicTask.objects.create(name="Sweep", task="x", interval=every)
        for user, status in ((staff, 403), (root, 200)):
            self.client.force_login(user)
            for page in (
                "django_celery_beat_periodictask",
                "django_celery_beat_intervalschedule",
                "django_celery_beat_crontabschedule",
                "django_celery_beat_clockedschedule",
                "django_celery_beat_solarschedule",
                "worker_uploads_workeraccount",
                "worker_uploads_corpusaccesstoken",
            ):
                for view in ("changelist", "add"):
                    with self.subTest(user=user, page=page, view=view):
                        url = reverse(f"admin:{page}_{view}")
                        self.assertEqual(self.client.get(url).status_code, status)
            url = reverse(
                "admin:django_celery_beat_periodictask_change", args=[task.pk]
            )
            self.assertEqual(self.client.get(url).status_code, status)

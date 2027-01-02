"""Publishing a corpus, closing it again, and what moves along with it."""

from contextlib import nullcontext
from datetime import timedelta
from io import BytesIO, StringIO
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import AnonymousUser, Group
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from walls import barriers
from walls.shortcuts import assign_perms

from config.graphql.schema import schema
from config.graphql.testing import Client
from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import (
    TOKEN_LABEL,
    Annotation,
    AnnotationLabel,
    LabelSet,
    Relationship,
)
from opencontractserver.constants.celery import CORPUS_LOCK_ABANDONED_SECONDS
from opencontractserver.corpuses.admin import CorpusAdmin
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import (
    CorpusDocumentService,
    CorpusService,
    CorpusVisibilityService,
    DocumentLifecycleService,
)
from opencontractserver.document_imports.services import (
    ChunkedUploadError,
    import_document_for_user,
    import_documents_zip_for_user,
    import_zip_to_corpus_for_user,
    start_chunked_upload,
)
from opencontractserver.documents.models import (
    Document,
    DocumentAnalysisRow,
    DocumentPath,
)
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.shared.services.authorization import sources
from opencontractserver.shared.services.base import BaseService
from opencontractserver.tasks.corpus_tasks import release_abandoned_corpus_locks
from opencontractserver.tasks.permissioning_tasks import make_corpus_public_task
from opencontractserver.tests.helpers import execute_as
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user
from opencontractserver.worker_uploads.models import CorpusAccessToken, WorkerAccount


class PublicationCase(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="owner")
        self.member = User.objects.create_user(username="member")
        self.corpus = Corpus.objects.create(title="Deals", creator=self.owner)

    def upload(self, text, path="/lease.txt", **kwargs):
        document, _, _ = self.corpus.import_content(
            content=text.encode(),
            user=self.owner,
            path=path,
            filename="lease.txt",
            file_type="text/plain",
            **kwargs,
        )
        return document

    def is_public(self, *rows):
        flags = []
        for row in rows:
            row.refresh_from_db()
            flags.append(row.is_public)
        return flags

    def set_public(self, value, user=None):
        """Change visibility and run the work that the request queued."""
        with self.captureOnCommitCallbacks(execute=True):
            return CorpusService.set_visibility(
                user or self.owner, Corpus.objects.get(pk=self.corpus.pk), value
            )


class ClosingCorpusTests(PublicationCase):
    def test_versions_and_trash_close_with_the_corpus(self):
        self.assertTrue(self.set_public(True).ok)
        self.corpus.refresh_from_db()
        first = self.upload("Rent is 10")
        second = self.upload("Rent is 12")
        self.assertEqual(self.is_public(first, second), [True, True])

        trashed = self.upload("Old terms", path="/old.txt")
        self.corpus.remove_document(document=trashed, user=self.owner)
        Document.objects.filter(pk=trashed.pk).update(is_public=True)  # legacy row

        self.assertTrue(self.set_public(False).ok)
        self.assertEqual(self.is_public(first, second, trashed), [False] * 3)

    def test_results_close_with_the_corpus(self):
        own = {"creator": self.owner}
        document = self.upload("Rent is 10")
        fieldset = Fieldset.objects.create(name="Terms", **own)
        column = Column.objects.create(name="Rent", fieldset=fieldset, **own)
        analyzer = Analyzer.objects.create(id="rent", task_name="tasks.rent", **own)
        extract = Extract.objects.create(corpus=self.corpus, fieldset=fieldset, **own)
        analysis = Analysis.objects.create(
            analyzer=analyzer, analyzed_corpus=self.corpus, **own
        )
        row = {"document": document, **own}
        results = (
            document,
            extract,
            analysis,
            Datacell.objects.create(extract=extract, column=column, **row),
            DocumentAnalysisRow.objects.create(extract=extract, **row),
            DocumentAnalysisRow.objects.create(analysis=analysis, **row),
        )
        self.set_public(True)
        self.assertEqual(self.is_public(*results, fieldset, analyzer), [True] * 8)
        self.set_public(False)
        # Other corpuses can use the fieldset and the analyzer.
        self.assertEqual(
            self.is_public(*results, fieldset, analyzer), [False] * 6 + [True] * 2
        )

    def test_annotations_keep_a_flag_that_gives_no_access(self):
        own = {"corpus": self.corpus, "creator": self.owner, "structural": True}
        own["document"] = self.upload("Rent is 10")
        rows = (Annotation.objects.create(**own), Relationship.objects.create(**own))
        for public in (True, False):
            self.set_public(public)
            self.assertEqual(self.is_public(*rows), [True] * 2)
            for row in rows:
                for user in (self.member, AnonymousUser()):
                    visible = type(row).objects.visible_to_user(user)
                    self.assertEqual(visible.filter(pk=row.pk).exists(), public)
                    self.assertEqual(row.user_can(user, P.READ), public)

    def test_import_with_an_old_instance_follows_the_corpus(self):
        self.set_public(True)
        old = Corpus.objects.get(pk=self.corpus.pk)
        self.set_public(False)
        source = Document.objects.create(title="Lease", creator=self.owner)
        copy, _, _ = old.add_document(document=source, user=self.owner)
        self.corpus.is_public = True  # what a running import still remembers
        self.assertEqual(self.is_public(copy, self.upload("Rent")), [False] * 2)

    def test_restoring_in_a_private_corpus_publishes_nothing(self):
        document = self.upload("Rent is 10")
        path = self.corpus.remove_document(document=document, user=self.owner)[0]
        DocumentLifecycleService.restore_document(self.owner, path)
        self.assertEqual(self.is_public(document), [False])

    def test_removing_a_document_closes_its_earlier_versions(self):
        self.set_public(True)
        self.corpus.refresh_from_db()
        versions = [self.upload(text) for text in ("one", "two", "three")]
        other = self.upload("stays", path="/other.txt")
        self.corpus.remove_document(document=versions[-1], user=self.owner)
        self.assertEqual(self.is_public(*versions, other), [False] * 3 + [True])

    def test_one_of_two_simultaneous_deletions_is_refused(self):
        document = self.upload("Rent is 10")

        def deleted_meanwhile(document, corpus):
            self.assertTrue(corpus.remove_document(document=document, user=self.owner))
            return True

        with patch.object(
            CorpusDocumentService,
            "_check_document_in_corpus",
            side_effect=deleted_meanwhile,
        ):
            deleted, error = DocumentLifecycleService.soft_delete_document(
                self.owner, document, self.corpus
            )
        self.assertFalse(deleted)
        self.assertIn("no active path", error)
        trash = DocumentPath.objects.filter(document=document, is_deleted=True)
        self.assertEqual(trash.count(), 1)

    def test_new_version_in_a_private_corpus_starts_private(self):
        shared = self.upload("Public summary", is_public=True)
        draft = self.upload("Confidential draft")
        self.assertEqual(draft.version_tree_id, shared.version_tree_id)
        self.assertEqual(self.is_public(shared, draft), [True, False])


class OwnRowsTests(PublicationCase):
    """Publishing decides for the publisher's rows only."""

    def rows(self, creator):
        fieldset = Fieldset.objects.create(
            name=f"Terms of {creator}", description="", creator=creator
        )
        analyzer = Analyzer.objects.create(
            id=f"analyzer-{creator}",
            description="",
            task_name=f"tasks.{creator}",
            creator=creator,
        )
        return (
            fieldset,
            analyzer,
            Extract.objects.create(
                name="Extract", corpus=self.corpus, fieldset=fieldset, creator=creator
            ),
            Analysis.objects.create(
                analyzer=analyzer, analyzed_corpus=self.corpus, creator=creator
            ),
        )

    def contents(self, creator, document):
        """One row of each kind that an extract or analysis can have many of."""
        fieldset, _, extract, analysis = self.rows(creator)
        column = Column.objects.create(
            fieldset=fieldset, name="Rent", output_type="str", creator=creator
        )
        row = {"document": document, "creator": creator}
        placed = {"corpus": self.corpus, **row}
        return (
            Datacell.objects.create(extract=extract, column=column, **row),
            DocumentAnalysisRow.objects.create(analysis=analysis, **row),
            Annotation.objects.create(created_by_extract=extract, **placed),
            Relationship.objects.create(created_by_analysis=analysis, **placed),
        )

    def test_contents_open_with_the_extract_or_analysis_that_made_them(self):
        document = self.upload("Rent is 10")
        own = self.contents(self.owner, document)
        others = self.contents(self.member, document)
        self.assertTrue(self.set_public(True).ok)
        self.assertEqual(self.is_public(*own), [True] * 4)
        self.assertEqual(self.is_public(*others), [False] * 4)

    def test_nothing_shows_before_the_corpus_opens_or_after_a_failure(self):
        own = self.contents(self.owner, self.upload("Rent is 10"))
        set_permissions_for_obj_to_user(self.member, self.corpus, [P.READ])
        stranger = User.objects.create_user(username="stranger")
        flags: list[bool] = []
        seen: list[object] = []

        def save(**kwargs):
            flags.extend(self.is_public(*own))
            for user in (self.member, stranger):
                for rows in (
                    sources.extract_details(user),
                    sources.datacell_details(Datacell.objects.all(), user),
                    sources.analysis_details(user),
                    sources.analysis_rows(DocumentAnalysisRow.objects.all(), user),
                    Annotation.objects.visible_to_user(user),
                    Relationship.objects.visible_to_user(user),
                ):
                    seen.extend(rows)
            raise ValidationError("conflict")

        with patch.object(Corpus, "save", side_effect=save):
            self.set_public(True)
        self.assertEqual((flags, seen), ([True] * 4, []))
        self.assertEqual(self.is_public(self.corpus, *own), [False] * 5)
        self.assertFalse(self.corpus.backend_lock)

    def test_owner_publishes_and_closes_own_rows(self):
        own, others = self.rows(self.owner), self.rows(self.member)
        self.assertTrue(self.set_public(True).ok)
        self.assertEqual(self.is_public(*own), [True] * 4)
        self.assertEqual(self.is_public(*others), [False] * 4)

        self.set_public(False)
        # The fieldset and the analyzer can be in use elsewhere.
        self.assertEqual(self.is_public(*own), [True, True, False, False])

    def test_delegate_does_not_publish_the_owners_rows(self):
        own, others = self.rows(self.owner), self.rows(self.member)
        set_permissions_for_obj_to_user(
            self.member, self.corpus, [P.READ, P.PERMISSION]
        )
        self.assertTrue(self.set_public(True, self.member).ok)
        self.assertEqual(self.is_public(self.corpus), [True])
        self.assertEqual(self.is_public(*own), [False] * 4)
        self.assertEqual(self.is_public(*others), [True] * 4)

    def test_label_set_is_shown_while_the_corpus_is_public(self):
        """The rows keep their own flags, whoever owns them."""
        reader = User.objects.create_user(username="reader")
        shows = BaseService.is_readable
        for owner in (self.owner, self.member):
            with self.subTest(owner=owner.username):
                labels = LabelSet.objects.create(title=owner.username, creator=owner)
                label = AnnotationLabel.objects.create(
                    text="Clause", label_type=TOKEN_LABEL, creator=owner
                )
                shared = AnnotationLabel.objects.create(
                    text="Shared", label_type=TOKEN_LABEL, creator=owner
                )
                labels.annotation_labels.add(label, shared)
                set_permissions_for_obj_to_user(self.owner, labels, [P.READ, P.UPDATE])
                other = LabelSet.objects.create(title="Other", creator=self.member)
                other.annotation_labels.add(shared)
                Corpus.objects.filter(pk=self.corpus.pk).update(
                    label_set=labels, is_public=False
                )
                for public in (True, False):
                    self.assertTrue(self.set_public(public).ok)
                    self.assertEqual(self.is_public(labels, label, shared), [False] * 3)
                    for user in (reader, AnonymousUser()):
                        self.assertEqual(shows(LabelSet, labels.pk, user), public)
                        for row in (label, shared):
                            self.assertEqual(
                                shows(AnnotationLabel, row.pk, user), public
                            )
                        self.assertFalse(shows(LabelSet, other.pk, user))


class LabelSetOfAPublicCorpusTests(PublicationCase):
    """Everyone sees the label set of a public corpus, so READ on it is not enough."""

    def setUp(self):
        super().setUp()
        self.labels = LabelSet.objects.create(title="Firm", creator=self.member)
        set_permissions_for_obj_to_user(self.owner, self.labels, [P.READ])

    def use(self, labels, **fields) -> dict:
        return execute_as(
            self.owner,
            """mutation ($id: String!, $labels: String, $title: String) {
                updateCorpus(id: $id, labelSet: $labels, title: $title) { ok message }
            }""",
            id=to_global_id("CorpusType", self.corpus.pk),
            labels=labels and to_global_id("LabelSetType", labels.pk),
            **fields,
        )["updateCorpus"]

    def corpus_labels(self):
        self.corpus.refresh_from_db()
        return self.corpus.label_set

    def test_publishing_takes_the_right_to_edit_a_private_set(self):
        self.assertTrue(self.use(self.labels)["ok"])
        result = self.set_public(True)
        self.assertFalse(result.ok)
        self.assertEqual(result.error, CorpusVisibilityService.PRIVATE_LABELS)
        self.assertEqual(self.is_public(self.corpus), [False])
        self.assertFalse(self.corpus.backend_lock)

        set_permissions_for_obj_to_user(self.owner, self.labels, [P.READ, P.UPDATE])
        self.assertTrue(self.set_public(True).ok)
        self.assertEqual(self.is_public(self.corpus), [True])

    def test_a_set_made_for_the_corpus_goes_with_it(self):
        """The publisher needs the right to publish the corpus, and no more."""
        self.corpus.ensure_label_and_labelset(
            label_text="Clause", creator_id=self.owner.pk
        )
        set_permissions_for_obj_to_user(
            self.member, self.corpus, [P.READ, P.PERMISSION]
        )
        self.assertFalse(self.corpus_labels().user_can(self.member, P.UPDATE))
        self.assertTrue(self.set_public(True, self.member).ok)

    def test_the_set_of_another_corpus_takes_more_than_editing_that_corpus(self):
        theirs = Corpus.objects.create(title="Theirs", creator=self.member)
        theirs.ensure_label_and_labelset(
            label_text="Fraud theory", creator_id=self.member.pk
        )
        set_permissions_for_obj_to_user(self.owner, theirs, [P.READ, P.UPDATE])
        self.assertTrue(theirs.label_set.user_can(self.owner, P.UPDATE))
        self.assertTrue(self.use(theirs.label_set)["ok"])
        self.assertEqual(
            self.set_public(True).error, CorpusVisibilityService.PRIVATE_LABELS
        )

    def test_a_set_chosen_just_before_the_corpus_is_locked_is_checked(self):
        def choose_meanwhile(corpus):
            self.assertTrue(self.use(self.labels)["ok"])

        with patch(
            "opencontractserver.corpuses.services.visibility"
            ".CorpusVisibilityService.check_publication",
            side_effect=choose_meanwhile,
        ):
            self.assertEqual(
                self.set_public(True).error, CorpusVisibilityService.PRIVATE_LABELS
            )
        self.assertEqual(self.is_public(self.corpus), [False])
        self.assertFalse(self.corpus.backend_lock)

    def test_a_set_chosen_while_the_corpus_is_published_waits(self):
        """The corpus was private when the request read it."""

        def publish_meanwhile(*args):
            self.assertTrue(
                CorpusService.set_visibility(
                    self.owner, Corpus.objects.get(pk=self.corpus.pk), True
                ).ok
            )
            return False

        with patch(
            "opencontractserver.shared.services.records.RecordService.is_locked_by_other",
            side_effect=publish_meanwhile,
        ):
            self.assertIn("meanwhile", self.use(self.labels)["message"])
        self.assertIsNone(self.corpus_labels())

    def test_other_sets_are_no_obstacle(self):
        own = LabelSet.objects.create(title="Own", creator=self.owner)
        public = LabelSet.objects.create(
            title="Public", creator=self.member, is_public=True
        )
        for labels in (own, public, None):
            with self.subTest(labels=str(labels)):
                self.assertTrue(self.use(labels)["ok"])
                self.assertTrue(self.set_public(True).ok)
                self.assertTrue(self.set_public(False).ok)

    def test_a_public_corpus_takes_no_private_set_of_someone_else(self):
        own = LabelSet.objects.create(title="Own", creator=self.owner)
        self.assertTrue(self.set_public(True).ok)
        refused = self.use(self.labels)
        self.assertFalse(refused["ok"])
        self.assertIn(CorpusVisibilityService.PRIVATE_LABELS, refused["message"])
        self.assertIsNone(self.corpus_labels())

        self.assertTrue(self.use(own)["ok"])
        self.assertEqual(self.corpus_labels(), own)
        set_permissions_for_obj_to_user(self.owner, self.labels, [P.READ, P.UPDATE])
        self.assertTrue(self.use(self.labels)["ok"])
        self.assertEqual(self.corpus_labels(), self.labels)

    def test_a_corpus_that_shows_the_set_already_can_still_be_edited(self):
        Corpus.objects.filter(pk=self.corpus.pk).update(
            is_public=True, label_set=self.labels
        )
        self.assertTrue(self.use(self.labels, title="Renamed")["ok"])
        self.assertEqual(self.corpus_labels(), self.labels)
        self.assertEqual(self.corpus.title, "Renamed")
        self.assertTrue(self.use(None)["ok"])
        self.assertIsNone(self.corpus_labels())
        self.assertFalse(self.use(self.labels)["ok"])


class QueuedPublicationTests(PublicationCase):
    TASK = "opencontractserver.tasks.permissioning_tasks.make_corpus_public_task.si"

    def test_corpus_is_busy_until_the_queued_work_finishes(self):
        with patch(self.TASK):
            self.assertTrue(self.set_public(True).ok)
        for value in (False, True):
            result = self.set_public(value)
            self.assertEqual((result.ok, result.error), (False, CorpusService.BUSY))
        # ``self.corpus`` was read before the lock was taken.
        late = CorpusService.set_visibility(self.owner, self.corpus, True)
        self.assertEqual((late.ok, late.error), (False, CorpusService.BUSY))

        self.assertTrue(make_corpus_public_task(self.corpus.pk)["ok"])
        self.assertTrue(self.set_public(False).ok)
        self.corpus.refresh_from_db()
        self.assertFalse(self.corpus.is_public or self.corpus.backend_lock)

    def test_only_an_abandoned_lock_is_released(self):
        def age(**since):
            Corpus.objects.update(modified=timezone.now() - timedelta(**since))

        age(days=30)
        self.assertTrue(CorpusService.claim_lock(self.corpus.pk))
        self.assertEqual(release_abandoned_corpus_locks(), 0)
        age(seconds=CORPUS_LOCK_ABANDONED_SECONDS + 1)
        self.assertEqual(release_abandoned_corpus_locks(), 1)
        self.assertTrue(CorpusService.claim_lock(self.corpus.pk))

    def test_locked_corpus_says_why_it_cannot_be_edited(self):
        CorpusService.claim_lock(self.corpus.pk)
        corpus_id = to_global_id("CorpusType", self.corpus.pk)
        result = Client(schema, context_value=SimpleNamespace(user=self.owner)).execute(
            f'mutation {{ updateCorpus(id: "{corpus_id}", slug: "new") {{ message }} }}'
        )
        self.assertIn(
            "locked by the backend", result["data"]["updateCorpus"]["message"]
        )

    def test_admin_action_skips_locked_corpuses(self):
        free = Corpus.objects.create(title="Free", creator=self.owner)
        CorpusService.claim_lock(self.corpus.pk)
        action = CorpusAdmin(Corpus, AdminSite())
        selected = Corpus.objects.filter(pk__in=[self.corpus.pk, free.pk])
        with patch(self.TASK) as task, patch.object(action, "message_user") as tell:
            action.make_public(None, selected)
        task.assert_called_once_with(corpus_id=free.pk)
        self.assertIn("Skipped 1", tell.call_args.args[1])

    def test_closing_wins_over_publishing_a_public_corpus_again(self):
        self.set_public(True)

        def closed_meanwhile(contents):
            self.set_public(False)
            return nullcontext()

        with patch.object(CorpusVisibilityService, "_opened", closed_meanwhile):
            self.assertFalse(make_corpus_public_task(self.corpus.pk)["ok"])
        self.assertEqual(self.is_public(self.corpus), [False])

    def test_failed_work_releases_the_corpus(self):
        for case, failure, outcome in (
            (
                "queueing fails, and the caller hears about it",
                patch(self.TASK, side_effect=ConnectionError),
                self.assertRaises(ConnectionError),
            ),
            (
                "the queued work fails later",
                patch.object(
                    CorpusVisibilityService, "publish", side_effect=ValueError
                ),
                nullcontext(),
            ),
        ):
            with self.subTest(case):
                with failure, outcome:
                    self.set_public(True)
                self.corpus.refresh_from_db()
                self.assertFalse(self.corpus.is_public or self.corpus.backend_lock)


class LostRightTests(PublicationCase):
    """Time passes between the request and the work. The rights can change."""

    TASK = "opencontractserver.tasks.permissioning_tasks.make_corpus_public_task.si"

    def setUp(self):
        super().setUp()
        self.document = self.upload("Rent is 10")
        self.labels = LabelSet.objects.create(title="Codes", creator=self.owner)
        set_permissions_for_obj_to_user(
            self.member, self.corpus, [P.READ, P.PERMISSION]
        )

    def publish_after(self, change, user):
        """Queue a publication, make ``change``, and only then run the work."""
        with patch(self.TASK) as queued:
            self.assertTrue(self.set_public(True, user).ok)
        change()
        return make_corpus_public_task(**queued.call_args.kwargs)

    def assert_still_private(self, outcome):
        self.assertFalse(outcome["ok"])
        self.corpus.refresh_from_db()
        self.assertFalse(self.corpus.is_public or self.corpus.backend_lock)
        self.assertEqual(self.is_public(self.document), [False])

    def test_a_revoked_publisher_publishes_nothing(self):
        analysis = Analysis.objects.create(
            analyzer=Analyzer.objects.create(
                id="rent", task_name="tasks.rent", creator=self.member
            ),
            analyzed_corpus=self.corpus,
            creator=self.member,
        )
        row = DocumentAnalysisRow.objects.create(
            analysis=analysis, document=self.document, creator=self.member
        )
        for left in ([], [P.READ], [P.CRUD], [P.PERMISSION]):
            with self.subTest(left):
                set_permissions_for_obj_to_user(
                    self.member, self.corpus, [P.READ, P.PERMISSION]
                )
                outcome = self.publish_after(
                    lambda: set_permissions_for_obj_to_user(
                        self.member, self.corpus, left
                    ),
                    self.member,
                )
                self.assert_still_private(outcome)
                self.assertIn(
                    CorpusVisibilityService.PUBLISH_DENIED, outcome["message"]
                )
                self.assertEqual(self.is_public(analysis, row), [False, False])

    def test_a_right_through_a_group_ends_with_the_membership(self):
        set_permissions_for_obj_to_user(self.member, self.corpus, [])
        group = Group.objects.create(name="Publishers")
        assign_perms(["read_corpus", "permission_corpus"], group, self.corpus)
        group.user_set.add(self.member)
        self.assert_still_private(
            self.publish_after(lambda: group.user_set.clear(), self.member)
        )

    def test_a_deactivated_or_deleted_publisher_publishes_nothing(self):
        accounts = User.objects.filter(pk=self.member.pk)
        for change in (lambda: accounts.update(is_active=False), accounts.delete):
            with self.subTest(change):
                accounts.update(is_active=True)
                self.assert_still_private(self.publish_after(change, self.member))

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_wall_stops_the_creator_too(self):
        def screen():
            barriers.screen("Conflict", [self.owner], [self.corpus])

        self.assert_still_private(self.publish_after(screen, self.owner))

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_wall_around_reading_is_enough(self):
        def screen():
            barriers.screen(
                "Conflict",
                [self.owner],
                [self.corpus],
                permissions=["corpuses.read_corpus"],
            )

        self.assert_still_private(self.publish_after(screen, self.owner))

    def test_another_label_set_is_checked_as_well(self):
        def swap():
            Corpus.objects.filter(pk=self.corpus.pk).update(label_set=self.labels)

        outcome = self.publish_after(swap, self.member)
        self.assert_still_private(outcome)
        self.assertIn(CorpusVisibilityService.PRIVATE_LABELS, outcome["message"])

    def test_who_kept_the_right_publishes(self):
        for user in (self.owner, self.member):
            with self.subTest(user.username):
                self.assertTrue(self.publish_after(lambda: None, user)["ok"])
                self.assertEqual(self.is_public(self.corpus, self.document), [True] * 2)
                self.set_public(False)

    def test_the_admin_action_needs_nobodys_right(self):
        User.objects.filter(pk=self.owner.pk).update(is_active=False)
        action = CorpusAdmin(Corpus, AdminSite())
        with patch.object(action, "message_user"):
            action.make_public(None, Corpus.objects.filter(pk=self.corpus.pk))
        self.assertEqual(self.is_public(self.corpus, self.document), [True] * 2)


class PublicUploadTests(PublicationCase):
    def import_as(self, user):
        return import_document_for_user(
            user=user,
            file_bytes=b"Rent is 10",
            filename="lease.txt",
            title="Lease",
            description="",
            make_public=True,
            add_to_corpus_id=self.corpus.pk,
        )

    def test_public_upload_takes_the_right_to_publish(self):
        set_permissions_for_obj_to_user(self.member, self.corpus, [P.CRUD])
        denied = self.import_as(self.member)
        self.assertIsNone(denied.document)
        self.assertEqual(denied.error, CorpusVisibilityService.PUBLISH_DENIED)
        self.assertFalse(self.corpus.has_documents())

        self.assertTrue(self.import_as(self.owner).document.is_public)

        self.set_public(True)
        self.assertTrue(self.import_as(self.member).document.is_public)

    def test_public_archives_take_the_right_to_publish(self):
        set_permissions_for_obj_to_user(self.member, self.corpus, [P.CRUD])
        for user in (self.owner, self.member):
            user.is_usage_capped = False
            user.save()
        worker = WorkerAccount.create_with_user(name="Scanner", creator=self.owner)
        token, _ = CorpusAccessToken.create_token(
            worker_account=worker, corpus=self.corpus
        )
        archive = BytesIO()
        with ZipFile(archive, "w") as files:
            files.writestr("lease.txt", "Rent is 10")

        def bulk(user):
            return import_documents_zip_for_user(
                user=user,
                zip_source=archive.getvalue(),
                add_to_corpus_id=self.corpus.pk,
                make_public=True,
            )

        def tree(user, access_token=None):
            return import_zip_to_corpus_for_user(
                user=user,
                zip_source=archive.getvalue(),
                corpus_id=self.corpus.pk,
                make_public=True,
                access_token=access_token,
            )

        def chunked(user, kind, field, access_token=None):
            return start_chunked_upload(
                user=user,
                kind=kind,
                filename="lease.zip",
                total_size=1,
                chunk_size=1,
                total_chunks=1,
                metadata={field: self.corpus.pk, "title": "x", "make_public": True},
                access_token=access_token,
            )

        denied = CorpusVisibilityService.PUBLISH_DENIED
        for user, *upload in (
            (self.member, "document", "add_to_corpus_id"),
            (self.member, "documents_zip", "add_to_corpus_id"),
            (self.member, "zip_to_corpus", "corpus_id"),
            (self.owner, "zip_to_corpus", "corpus_id", token),
        ):
            with self.subTest(upload), self.assertRaisesMessage(
                ChunkedUploadError, denied
            ):
                chunked(user, *upload)
        chunked(self.owner, "zip_to_corpus", "corpus_id")
        for result in (bulk(self.member), tree(self.member), tree(self.owner, token)):
            self.assertEqual((result.job_id, result.error), (None, denied))
        for result in (bulk(self.owner), tree(self.owner)):
            self.assertIsNone(result.error)

    def import_after(self, change, start, **options):
        """Queue an archive of one public document, make ``change``, then run it."""
        archive = BytesIO()
        with ZipFile(archive, "w") as files:
            files.writestr("lease.txt", "Rent is 10")
        self.member.is_usage_capped = False
        self.member.save()
        with patch("opencontractserver.document_imports.services.chain") as queued:
            started = start(
                user=self.member,
                zip_source=archive.getvalue(),
                make_public=True,
                **options,
            )
        self.assertIsNone(started.error)
        change()
        return queued.call_args.args[0].apply().get()

    def test_queued_archives_are_checked_again(self):
        def revoke():
            set_permissions_for_obj_to_user(self.member, self.corpus, [P.CRUD])

        for start, name in (
            (import_documents_zip_for_user, "add_to_corpus_id"),
            (import_zip_to_corpus_for_user, "corpus_id"),
        ):
            target = {name: self.corpus.pk}
            with self.subTest(start.__name__):
                set_permissions_for_obj_to_user(
                    self.member, self.corpus, [P.CRUD, P.PERMISSION]
                )
                for change in (revoke, lambda: self.set_public(False)):
                    # The second one is queued for a public corpus with CRUD alone.
                    outcome = self.import_after(change, start, **target)
                    self.assertEqual(
                        outcome["errors"], [CorpusVisibilityService.PUBLISH_DENIED]
                    )
                    self.assertFalse(self.corpus.has_documents())
                    self.set_public(True)
                self.set_public(False)
                set_permissions_for_obj_to_user(
                    self.member, self.corpus, [P.CRUD, P.PERMISSION]
                )
                outcome = self.import_after(lambda: None, start, **target)
                self.assertEqual(outcome["errors"], [])
                self.assertEqual(self.uploads(outcome), [True])
                Corpus.objects.get(pk=self.corpus.pk).remove_document(
                    document=Document.objects.get(pk=outcome["document_ids"][0]),
                    user=self.owner,
                )

    def test_a_worker_archive_is_private_once_the_corpus_is(self):
        worker = WorkerAccount.create_with_user(name="Scanner", creator=self.owner)
        token, _ = CorpusAccessToken.create_token(
            worker_account=worker, corpus=self.corpus
        )
        for close, expected in ((False, [True]), (True, [False])):
            with self.subTest(close=close):
                self.set_public(True)
                outcome = self.import_after(
                    lambda: self.set_public(not close),
                    import_zip_to_corpus_for_user,
                    corpus_id=self.corpus.pk,
                    access_token=CorpusAccessToken.objects.get(pk=token.pk),
                    title_prefix=str(close),
                )
                self.assertEqual(self.uploads(outcome), expected)

    def uploads(self, outcome):
        return self.is_public(*Document.objects.filter(pk__in=outcome["document_ids"]))


class ReconcileCommandTests(PublicationCase):
    def run_command(self, *args):
        out = StringIO()
        call_command("reconcile_corpus_visibility", *args, stdout=out)
        return out.getvalue()

    def test_reports_first_and_closes_on_request(self):
        first = self.upload("Rent is 10")
        self.upload("Rent is 12")
        Document.objects.filter(pk=first.pk).update(is_public=True)
        fork = Corpus.objects.create(
            title="Fork", creator=self.member, parent=self.corpus, is_public=True
        )

        with CaptureQueriesContext(connection) as queries:
            report = self.run_command()
        self.assertFalse([q["sql"] for q in queries if "UPDATE" in q["sql"]])
        self.assertIn(
            f"Corpus {self.corpus.pk} 'Deals' of {self.owner}: 1 Document\n"
            f"  Documents: {first.pk}\n",
            report,
        )
        self.assertIn(f"Corpus {fork.pk} is a public fork", report)
        self.assertEqual(self.is_public(first), [True])

        self.assertIn("Found 0", self.run_command("--corpus", str(fork.pk)))
        applied = self.run_command("--apply")
        self.assertEqual(applied, report.replace("Found", "Closed"))
        self.assertEqual(self.is_public(first, fork), [False, True])

    def test_personal_corpus_is_closed_only_by_name(self):
        self.corpus = Corpus.get_or_create_personal_corpus(self.owner)
        shared = self.upload("Published on purpose", is_public=True)
        self.assertIn("Closed 0", self.run_command("--apply"))
        self.assertEqual(self.is_public(shared), [True])
        self.run_command("--apply", "--corpus", str(self.corpus.pk))
        self.assertEqual(self.is_public(shared), [False])

    def test_trash_of_a_public_corpus_is_closed(self):
        self.set_public(True)
        self.corpus.refresh_from_db()
        trashed, live = self.upload("Old", path="/old.txt"), self.upload("New")
        self.corpus.remove_document(document=trashed, user=self.owner)
        Document.objects.filter(pk=trashed.pk).update(is_public=True)  # legacy row
        self.assertIn(f"Documents: {trashed.pk}\n", self.run_command("--apply"))
        self.assertEqual(self.is_public(trashed, live), [False, True])

    def test_corpus_deleted_during_the_run_is_skipped(self):
        first = self.upload("Rent is 10", is_public=True)
        later = Corpus.objects.create(title="Later", creator=self.owner)

        class Output(StringIO):
            def write(self, text):
                if text.startswith("Corpus "):
                    Corpus.objects.filter(pk=later.pk).delete()
                return super().write(text)

        out = Output()
        call_command("reconcile_corpus_visibility", "--apply", stdout=out)
        self.assertFalse(Corpus.objects.filter(pk=later.pk).exists())
        self.assertIn("Closed 1 row(s)", out.getvalue())
        self.assertEqual(self.is_public(first), [False])

    def test_corpus_published_during_the_run_stays_open(self):
        first, own = self.corpus, {"creator": self.owner}
        self.upload("Rent is 10", is_public=True)
        self.corpus = Corpus.objects.create(title="Later", **own)
        fieldset = Fieldset.objects.create(name="Terms", **own)
        extract = Extract.objects.create(corpus=self.corpus, fieldset=fieldset, **own)
        publish = self.set_public

        class Output(StringIO):
            def write(self, text):
                if text.startswith(f"Corpus {first.pk}"):
                    publish(True)
                return super().write(text)

        call_command("reconcile_corpus_visibility", "--apply", stdout=Output())
        self.assertEqual(self.is_public(self.corpus, extract), [True] * 2)

"""What a name gives away: login names, private corpuses and analyzers, hidden rows."""

from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch

from django.apps import apps
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient
from walls import barriers

from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.analyzer.views import _create_analysis_notification
from opencontractserver.annotations.models import (
    TOKEN_LABEL,
    Annotation,
    AnnotationLabel,
    CorpusReference,
    LabelSet,
    StructuralAnnotationSet,
)
from opencontractserver.badges.models import Badge, UserBadge
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
    CorpusModerator,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.enrichment import constants as enrichment
from opencontractserver.enrichment.services import CorpusReferenceService
from opencontractserver.enrichment.services.enrichment_service import EnrichmentService
from opencontractserver.llms.tools.core_tools import create_markdown_link
from opencontractserver.llms.tools.moderation_tools import (
    get_message_content,
    get_thread_context,
    get_thread_messages,
)
from opencontractserver.notifications.models import (
    Notification,
    NotificationTypeChoices,
)
from opencontractserver.shared.request_memo import answering
from opencontractserver.tests.helpers import execute_as
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)

LOGIN = "google-oauth2|owner@example.com"


class NamesTestCase(TestCase):
    """``owner`` has a corpus with one document. ``colleague`` starts without access."""

    owner: User
    colleague: User
    corpus: Corpus
    document: Document

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(LOGIN, slug="owner")
        cls.colleague = User.objects.create_user("colleague", slug="colleague")
        cls.corpus = cls.make_corpus("Matter", cls.owner)
        cls.document = cls.file(cls.corpus, "Lease", cls.owner)

    @staticmethod
    def make_corpus(title, creator):
        corpus = Corpus.objects.create(title=title, creator=creator)
        grant(creator, corpus, [P.CRUD])
        return corpus

    @staticmethod
    def file(corpus, title, creator, **fields):
        source = Document.objects.create(title=title, creator=creator, **fields)
        return corpus.add_document(document=source, user=creator)[0]

    def gid(self, row):
        return to_global_id(f"{type(row).__name__}Type", row.pk)


class LoginNameTests(NamesTestCase):
    """A username can be an email address or the subject of a sign-in provider."""

    def setUp(self):
        self.thread = Conversation.objects.create(
            title="Rent",
            chat_with_corpus=self.corpus,
            conversation_type=ConversationTypeChoices.THREAD,
            creator=self.colleague,
        )
        grant(self.colleague, self.corpus, [P.READ])

    def test_a_notification_names_the_actor_by_slug(self):
        with (
            patch(
                "opencontractserver.notifications.signals.async_to_sync"
            ) as async_to_sync,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.thread.lock(self.owner, reason="Settled")

        payload = async_to_sync.return_value.call_args.args[1]
        self.assertEqual(
            payload["actor"], {"id": str(self.owner.pk), "slug": self.owner.slug}
        )
        self.assertNotIn(LOGIN, str(payload))
        shown = execute_as(
            self.colleague, "{ notifications { edges { node { data } } } }"
        )
        self.assertIn("Settled", str(shown))
        self.assertNotIn(LOGIN, str(shown))

    def test_the_migration_cleans_stored_notifications(self):
        def notify(**data):
            return Notification.objects.create(
                recipient=self.colleague,
                notification_type=NotificationTypeChoices.THREAD_LOCKED,
                data=data,
            )

        old = notify(reason="Settled", moderator_username=LOGIN)
        other = notify(reason="Paid")
        migration = import_module(
            "opencontractserver.notifications.migrations.0009_drop_moderator_username"
        )
        with connection.schema_editor(atomic=False) as editor:
            migration.drop_moderator_username(apps, editor)

        old.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(old.data, {"reason": "Settled"})
        self.assertEqual(other.data, {"reason": "Paid"})

    def test_agents_read_slugs(self):
        message = ChatMessage.objects.create(
            conversation=self.thread, content="Agreed", creator=self.owner
        )
        self.thread.lock(self.owner)
        self.thread.pin(self.owner)

        context = get_thread_context(self.thread.pk, self.colleague.pk)
        self.assertEqual(context["creator_username"], self.colleague.slug)
        self.assertEqual(context["locked_by_username"], self.owner.slug)
        self.assertEqual(context["pinned_by_username"], self.owner.slug)
        for shown in (
            get_message_content(message.pk, self.colleague.pk),
            get_thread_messages(self.thread.pk, self.colleague.pk)[0],
        ):
            self.assertEqual(shown["creator_username"], self.owner.slug)


class PrivateCorpusNameTests(NamesTestCase):
    def test_a_link_leaves_out_a_corpus_the_reader_cannot_open(self):
        annotation = Annotation.objects.create(
            document=self.document,
            corpus=self.corpus,
            creator=self.owner,
            raw_text="Rent is due",
            page=1,
        )
        inside = f"/d/owner/{self.corpus.slug}/{self.document.slug}"
        named = f"{inside}?creator=owner"
        alone = f"/d/owner/{self.document.slug}"
        for user, url in ((self.owner, named), (self.colleague, alone)):
            grant(self.colleague, self.document, [P.READ])
            with self.subTest(user=user.slug):
                self.assertEqual(
                    create_markdown_link("document", self.document.pk, user.pk),
                    f"[Lease]({url})",
                )
        self.assertEqual(
            create_markdown_link("annotation", annotation.pk, self.owner.pk),
            f"[Rent is due]({named}&ann={annotation.pk})",
        )

    def test_a_standalone_structural_annotation_keeps_its_scope(self):
        annotation = Annotation.objects.create(
            document=self.document,
            structural=True,
            creator=self.owner,
            raw_text="Heading",
        )
        self.assertEqual(
            create_markdown_link("annotation", annotation.pk, self.owner.pk),
            f"[Heading](/d/owner/{self.document.slug}?ann={annotation.pk})",
        )

    def test_an_annotation_link_names_its_document_and_no_other_with_the_slug(self):
        other = self.file(self.corpus, "Another lease", self.colleague)
        Document.objects.filter(pk=other.pk).update(slug=self.document.slug)
        annotation = Annotation.objects.create(
            document=other, corpus=self.corpus, creator=self.owner, raw_text="Lease"
        )
        self.assertEqual(
            create_markdown_link("annotation", annotation.pk, self.owner.pk),
            f"[Lease](/d/owner/{self.corpus.slug}/{self.document.slug}"
            f"?creator={self.colleague.slug}&ann={annotation.pk})",
        )
        # A document that was never filed there has no address in the corpus.
        Annotation.objects.filter(pk=annotation.pk).update(
            document=Document.objects.create(title="Loose", creator=self.owner)
        )
        with self.assertRaisesMessage(ValueError, "cannot be linked in its corpus"):
            create_markdown_link("annotation", annotation.pk, self.owner.pk)

    def test_a_document_with_an_empty_slug_cannot_be_linked(self):
        Document.objects.filter(pk=self.document.pk).update(slug="")
        with self.assertRaisesMessage(ValueError, "has no slug"):
            create_markdown_link("document", self.document.pk, self.owner.pk)

    def test_a_link_uses_the_address_of_the_corpus(self):
        """Its owner comes first in the path, whoever wrote the document. The query
        says who did."""
        document = self.file(self.corpus, "Memo", self.colleague)
        grant(self.owner, document, [P.READ])
        self.assertEqual(
            create_markdown_link("document", document.pk, self.owner.pk),
            f"[Memo](/d/owner/{self.corpus.slug}/{document.slug}"
            f"?creator={self.colleague.slug})",
        )

    def test_a_hidden_row_and_a_missing_one_cannot_be_linked(self):
        thread = Conversation.objects.create(
            title="Rent", chat_with_corpus=self.corpus, creator=self.owner
        )
        for kind, row in (
            ("corpus", self.corpus),
            ("document", self.document),
            ("conversation", thread),
        ):
            for user_id in (self.colleague.pk, None):
                with self.subTest(kind=kind, user_id=user_id):
                    with self.assertRaisesMessage(ValueError, "does not exist"):
                        create_markdown_link(kind, row.pk, user_id)

    def cite(self):
        """A citation in the owner's corpus of a law that nobody has linked yet."""
        mention = Annotation.objects.create(
            document=self.document,
            corpus=self.corpus,
            creator=self.owner,
            raw_text="8 Del. C. § 122",
            page=1,
        )
        return CorpusReference.objects.create(
            corpus=self.corpus,
            reference_type=enrichment.REF_LAW,
            source_annotation=mention,
            canonical_key="dgcl:122",
            resolution_status=enrichment.STATUS_EXTERNAL,
            creator=self.owner,
        )

    def authority(self, creator, **fields):
        corpus = self.make_corpus(f"Authority of {creator.slug}", creator)
        self.file(
            corpus,
            "Section 122",
            creator,
            custom_meta={"canonical_key": "dgcl:122"},
            **fields,
        )
        return corpus

    def test_a_citation_is_linked_for_the_owner_of_the_corpus(self):
        """Not for whoever runs the enrichment."""
        grant(self.colleague, self.corpus, [P.CRUD])
        reference = self.cite()
        for creator, status in (
            (self.colleague, enrichment.STATUS_EXTERNAL),
            (self.owner, enrichment.STATUS_RESOLVED),
        ):
            authority = self.authority(creator)
            with self.subTest(authority=creator.slug):
                result = EnrichmentService().link_external_references(
                    corpus_id=self.corpus.pk, creator_id=self.colleague.pk
                )
                self.assertEqual(result["law_references_linked"], 0)
                self.assertEqual(result["links_restamped"], 0)
                reference = CorpusReference.objects.get(pk=reference.pk)
                self.assertEqual(reference.resolution_status, status)
                url = reference.source_annotation.link_url
                self.assertEqual(authority.slug in (url or ""), creator == self.owner)

    def test_links_to_public_law_outlive_the_account_of_the_owner(self):
        """Whoever goes on working in the corpus loses the others only."""
        grant(self.colleague, self.corpus, [P.CRUD])
        reference, authority = self.cite_and_link()
        User.objects.filter(pk=self.owner.pk).update(is_active=False)
        for public in (True, False):
            Corpus.objects.filter(pk=authority.pk).update(is_public=public)
            Document.objects.filter(path_records__corpus=authority).update(
                is_public=public
            )
            with self.subTest(public=public):
                EnrichmentService().link_external_references(
                    corpus_id=self.corpus.pk, creator_id=self.colleague.pk
                )
                linked = CorpusReference.objects.get(pk=reference.pk)
                self.assertEqual(linked.target_corpus_id == authority.pk, public)
                self.assertEqual(bool(linked.source_annotation.link_url), public)

    def test_new_public_law_reaches_the_corpus_of_a_deactivated_account(self):
        """The sweep after an import has nobody else to link the corpus for."""
        reference = self.cite()
        User.objects.filter(pk=self.owner.pk).update(is_active=False)
        authority = self.authority(self.colleague)
        for public in (False, True):
            Corpus.objects.filter(pk=authority.pk).update(is_public=public)
            Document.objects.filter(path_records__corpus=authority).update(
                is_public=public
            )
            with self.subTest(public=public):
                swept = EnrichmentService().relink_corpora_for_keys(["dgcl:122"])
                self.assertEqual(swept["corpora_checked"], 1)
                self.assertEqual(swept["corpora_failed"], 0)
                linked = CorpusReference.objects.get(pk=reference.pk)
                self.assertEqual(linked.target_corpus_id == authority.pk, public)

    def test_a_public_text_in_a_private_corpus_is_not_linked(self):
        """The link would name the corpus."""
        reference = self.cite()
        hidden = self.authority(self.colleague)
        Document.objects.filter(path_records__corpus=hidden).update(is_public=True)
        EnrichmentService().link_external_references(
            corpus_id=self.corpus.pk, creator_id=self.owner.pk
        )
        reference = CorpusReference.objects.get(pk=reference.pk)
        self.assertIsNone(reference.target_corpus_id)
        self.assertIsNone(reference.source_annotation.link_url)

    def cite_and_link(self):
        """The citation, and the corpus of the law that it leads the owner to."""
        reference = self.cite()
        authority = self.authority(self.owner)
        self.link()
        reference = CorpusReference.objects.get(pk=reference.pk)
        self.assertIn(authority.slug, reference.source_annotation.link_url or "")
        return reference, authority

    def link(self):
        EnrichmentService().link_external_references(
            corpus_id=self.corpus.pk, creator_id=self.owner.pk
        )

    def open_links(self, user):
        annotations = Annotation.objects.filter(document=self.document)
        return CorpusReferenceService.open_links(annotations, user)

    def test_a_stored_link_is_shown_to_those_who_can_open_it(self):
        """It is stored for the owner. Not every reader can open the authority."""
        grant(self.colleague, self.corpus, [P.READ])
        plain = Annotation.objects.create(
            document=self.document,
            corpus=self.corpus,
            creator=self.owner,
            link_url="/d/typed/by-hand",
            page=1,
        )
        reference, authority = self.cite_and_link()
        mention = reference.source_annotation

        query = """
            query ($corpus: ID!) {
                corpus(id: $corpus) {
                    documents { edges { node {
                        allAnnotations(corpusId: $corpus) { id linkUrl }
                    } } }
                }
            }
        """

        def shown(user):
            with CaptureQueriesContext(connection) as queries:
                data = execute_as(user, query, corpus=self.gid(self.corpus))
            asked = [q for q in queries if "corpusreference" in q["sql"]]
            self.assertEqual(len(asked), 1, "one query for all links of a document")
            (document,) = data["corpus"]["documents"]["edges"]
            rows = document["node"]["allAnnotations"]
            return {row["id"]: row["linkUrl"] for row in rows}

        everything = {mention.pk: mention.link_url, plain.pk: plain.link_url}
        for user, step, links in (
            (self.owner, "wrote it", everything),
            (self.colleague, "reads the citing corpus", {plain.pk: plain.link_url}),
            (self.colleague, "reads the authority too", everything),
        ):
            if step == "reads the authority too":
                grant(self.colleague, authority, [P.READ])
            with self.subTest(step, user=user.slug):
                self.assertEqual(self.open_links(user), links)
                self.assertEqual(
                    shown(user),
                    {
                        to_global_id("AnnotationType", pk): links.get(pk)
                        for pk in everything
                    },
                )

    def test_relinking_does_not_authorize_an_old_address(self):
        grant(self.colleague, self.corpus, [P.READ])
        reference, private = self.cite_and_link()
        stale = reference.source_annotation
        # Enrichment replaces a private authority after the page loaded the mention.
        DocumentPath.objects.filter(corpus=private).update(is_deleted=True)
        replacement = self.authority(self.colleague)
        grant(self.owner, replacement, [P.READ])
        target = Document.objects.get(path_records__corpus=replacement)
        grant(self.owner, target, [P.READ])
        self.link()
        current = Annotation.objects.get(pk=stale.pk)
        self.assertIn(replacement.slug, current.link_url)

        self.enterContext(answering(SimpleNamespace()))
        for mention in (stale, current, stale):
            links = CorpusReferenceService.open_links([mention], self.colleague)
            self.assertNotIn(stale.link_url, links.values())
            if mention is current:
                self.assertEqual(links, {current.pk: current.link_url})

    def test_shared_structural_links_are_checked_together_for_each_reader(self):
        grant(self.colleague, self.corpus, [P.READ])
        reference, _ = self.cite_and_link()
        structure = StructuralAnnotationSet.objects.create(content_hash="a" * 64)
        self.document.structural_annotation_set = structure
        self.document.save(update_fields=["structural_annotation_set"])
        mention = reference.source_annotation
        Annotation.objects.filter(pk=mention.pk).update(
            document=None, corpus=None, structural=True, structural_set=structure
        )
        mention.refresh_from_db()
        plain = Annotation.objects.create(
            structural=True,
            structural_set=structure,
            creator=self.owner,
            link_url="/d/typed/by-hand",
        )
        # Shared annotations have no single document to use for a deep link.
        with self.assertRaisesMessage(ValueError, "has no associated document"):
            create_markdown_link("annotation", plain.pk, self.owner.pk)
        self.enterContext(answering(SimpleNamespace()))
        with self.assertNumQueries(1):
            self.assertEqual(
                CorpusReferenceService.open_links([plain], self.colleague),
                {plain.pk: plain.link_url},
            )
            self.assertEqual(
                CorpusReferenceService.open_links([mention], self.colleague),
                {},
            )
        self.assertEqual(
            CorpusReferenceService.open_links([mention], self.owner),
            {mention.pk: mention.link_url},
        )

    def test_a_link_to_an_older_version_takes_read_on_that_version(self):
        reference, authority = self.cite_and_link()
        for corpus in (self.corpus, authority):
            grant(self.colleague, corpus, [P.READ])
        mention = reference.source_annotation
        self.assertIn(mention.pk, self.open_links(self.colleague))

        old = reference.target_document
        old.path_records.update(is_current=False)
        self.assertNotIn(mention.pk, self.open_links(self.colleague))
        grant(self.colleague, old, [P.READ])
        self.assertIn(mention.pk, self.open_links(self.colleague))

    def test_an_outside_link_does_not_depend_on_the_rows_beside_it(self):
        grant(self.colleague, self.corpus, [P.READ])
        reference, _ = self.cite_and_link()
        replaced = self.cite().source_annotation
        self.link()
        elsewhere = "https://example.com/dgcl"
        Annotation.objects.filter(pk=replaced.pk).update(link_url=elsewhere)
        self.assertEqual(self.open_links(self.colleague), {replaced.pk: elsewhere})

    def test_a_citation_and_its_link_change_together(self):
        """Without its target, nothing would tell that the link must stay hidden."""
        reference, authority = self.cite_and_link()
        DocumentPath.objects.filter(corpus=authority).update(is_deleted=True)
        with (
            patch.object(
                EnrichmentService, "_restamp_mention_links", side_effect=RuntimeError
            ),
            self.assertRaises(RuntimeError),
        ):
            self.link()
        reference.refresh_from_db()
        self.assertIsNotNone(reference.target_document_id)
        self.link()
        reference = CorpusReference.objects.get(pk=reference.pk)
        self.assertIsNone(reference.target_document_id)
        self.assertIsNone(reference.source_annotation.link_url)

    def test_a_link_to_a_deleted_document_is_not_shown(self):
        """The citation loses its target at once, its link with the next enrichment."""
        reference, authority = self.cite_and_link()
        DocumentPath.objects.filter(corpus=authority).delete()
        Document.objects.filter(pk=reference.target_document_id).delete()
        mention = Annotation.objects.get(pk=reference.source_annotation_id)
        self.assertIsNotNone(mention.link_url)
        self.assertEqual(self.open_links(self.owner), {})

    def test_a_finished_analysis_names_only_a_corpus_its_creator_can_read(self):
        analysis = Analysis.objects.create(
            analyzer=Analyzer.objects.create(
                id="task.clauses", task_name="tasks.clauses", creator=self.owner
            ),
            analyzed_corpus=self.corpus,
            creator=self.colleague,
        )
        for name in (None, "Matter"):
            with self.subTest(name=name):
                _create_analysis_notification(analysis, True)
                notice = Notification.objects.filter(recipient=self.colleague)
                self.assertEqual(notice.latest("pk").data["corpus_name"], name)
            grant(self.colleague, self.corpus, [P.READ])

    def test_a_badge_of_a_corpus_is_announced_to_its_readers(self):
        def notices():
            return Notification.objects.filter(
                recipient=self.colleague, notification_type="BADGE"
            ).count()

        for number, announced in ((1, False), (2, True)):
            badge = Badge.objects.create(
                name=f"Closed deal {number}",
                description="Project Falcon",
                icon="Award",
                badge_type="CORPUS",
                corpus=self.corpus,
                creator=self.owner,
            )
            before = notices()
            UserBadge.objects.create(
                user=self.colleague,
                badge=badge,
                corpus=self.corpus,
                awarded_by=self.owner,
            )
            with self.subTest(announced=announced):
                self.assertEqual(notices() - before, int(announced))
            grant(self.colleague, self.corpus, [P.READ])

    def test_a_saved_message_names_only_what_its_reader_can_open(self):
        grant(self.colleague, self.corpus, [P.READ])
        thread = Conversation.objects.create(
            title="Exit terms", chat_with_corpus=self.corpus, creator=self.colleague
        )
        message = ChatMessage.objects.create(
            conversation=thread, content="Sell in May", creator=self.colleague
        )
        save = """
            mutation ($id: ID!) { saveMessageToWorkspace(messageId: $id) { ok message } }
        """
        with patch(
            "opencontractserver.corpuses.services.WorkspaceService.save_markdown"
        ) as saved:
            for readable in (True, False):
                with self.subTest(readable=readable):
                    execute_as(
                        self.colleague, save, id=to_global_id("MessageType", message.pk)
                    )
                    saved.assert_called_once()
                    content = saved.call_args.kwargs["content"]
                    self.assertEqual("Matter" in content, readable)
                saved.reset_mock()
                grant(self.colleague, self.corpus, [])


class PrivateAnalyzerTests(NamesTestCase):
    def test_a_shared_analysis_does_not_share_its_analyzer(self):
        analyzer = Analyzer.objects.create(
            id="task.secret",
            task_name="tasks.secret",
            description="House prompt",
            manifest={"prompt": "Look for leverage"},
            input_schema={"type": "object"},
            creator=self.owner,
        )
        analysis = Analysis.objects.create(
            analyzer=analyzer, analyzed_corpus=self.corpus, creator=self.owner
        )
        grant(self.colleague, self.corpus, [P.READ])
        grant(self.colleague, analysis, [P.READ])
        query = """
            query ($id: ID!) {
                analysis(id: $id) {
                    id
                    analyzer { analyzerId description manifest inputSchema taskName }
                }
            }
        """

        def seen_by(user):
            return execute_as(user, query, id=self.gid(analysis))["analysis"]

        self.assertIsNone(seen_by(self.colleague)["analyzer"])
        self.assertEqual(seen_by(self.owner)["analyzer"]["taskName"], "tasks.secret")
        grant(self.colleague, analyzer, [P.READ])
        self.assertEqual(
            seen_by(self.colleague)["analyzer"], seen_by(self.owner)["analyzer"]
        )

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_readers_of_a_label_set_see_its_unscreened_labels(self):
        labels = LabelSet.objects.create(title="Matter labels", creator=self.owner)
        visible, screened = (
            AnnotationLabel.objects.create(
                text=text, label_type=TOKEN_LABEL, creator=self.owner
            )
            for text in ("Visible", "Screened")
        )
        labels.annotation_labels.add(visible, screened)
        self.corpus.label_set = labels
        self.corpus.save()
        barriers.screen("Conflict", [self.colleague], [screened])
        grant(self.colleague, self.corpus, [P.READ])
        query = """
            mutation ($id: String!) {
                smartLabelList(corpusId: $id) { ok labels { text } }
            }
        """

        def check():
            result = execute_as(self.colleague, query, id=self.gid(self.corpus))
            self.assertEqual(
                result["smartLabelList"], {"ok": True, "labels": [{"text": "Visible"}]}
            )

        grant(self.colleague, labels, [P.READ])
        check()
        grant(self.colleague, labels, [])
        labels.corpus = self.corpus
        labels.save()
        check()
        grant(self.colleague, self.corpus, [P.READ, P.CREATE])
        check()

    def test_the_labels_of_a_private_set_are_for_those_who_annotate(self):
        labels = LabelSet.objects.create(title="House labels", creator=self.owner)
        labels.annotation_labels.add(
            AnnotationLabel.objects.create(
                text="Public",
                label_type=TOKEN_LABEL,
                creator=self.owner,
                is_public=True,
            ),
            AnnotationLabel.objects.create(
                text="Leverage", label_type=TOKEN_LABEL, creator=self.owner
            ),
        )
        self.corpus.label_set = labels
        self.corpus.save()
        query = """
            mutation ($id: String!) {
                smartLabelList(corpusId: $id) { ok hasLabelset labels { text } }
            }
        """
        for rights, shown in (
            ([P.READ], ["Public"]),
            ([P.READ, P.CREATE], ["Public", "Leverage"]),
        ):
            grant(self.colleague, self.corpus, rights)
            with self.subTest(rights=rights):
                result = execute_as(self.colleague, query, id=self.gid(self.corpus))
                result = result["smartLabelList"]
                self.assertTrue(result["ok"])
                self.assertCountEqual([row["text"] for row in result["labels"]], shown)


class ExistenceTests(NamesTestCase):
    """A hidden row gets the same answer as one that does not exist."""

    MISSING = 999_999_999

    def moderate(self, mutation, user_pk, permissions=""):
        query = f"""
            mutation ($corpus: String!, $user: String!) {{
                {mutation}(corpusId: $corpus, userId: $user {permissions}) {{ ok message }}
            }}
        """
        result = execute_as(
            self.owner,
            query,
            corpus=self.gid(self.corpus),
            user=to_global_id("UserType", user_pk),
        )
        return result[mutation]

    def test_moderators_are_chosen_among_the_people_one_can_see(self):
        permissions = 'permissions: ["lock_threads"]'
        missing = self.moderate("addModerator", self.MISSING, permissions)
        self.assertFalse(missing["ok"])
        for flags in ({"is_profile_public": False}, {"is_active": False}):
            person = User.objects.create_user(
                f"hidden-{len(flags)}-{next(iter(flags))}"
            )
            User.objects.filter(pk=person.pk).update(**flags)
            with self.subTest(flags=flags):
                self.assertEqual(
                    self.moderate("addModerator", person.pk, permissions), missing
                )
                for mutation, extra in (
                    ("updateModeratorPermissions", permissions),
                    ("removeModerator", ""),
                ):
                    self.assertEqual(
                        self.moderate(mutation, person.pk, extra),
                        self.moderate(mutation, self.MISSING, extra),
                    )
        self.assertFalse(CorpusModerator.objects.exists())
        self.assertTrue(
            self.moderate("addModerator", self.colleague.pk, permissions)["ok"]
        )

    def test_a_moderator_who_hides_or_leaves_can_still_be_removed(self):
        CorpusModerator.objects.create(
            corpus=self.corpus, user=self.colleague, creator=self.owner
        )
        User.objects.filter(pk=self.colleague.pk).update(
            is_profile_public=False, is_active=False
        )
        self.assertTrue(self.moderate("removeModerator", self.colleague.pk)["ok"])
        self.assertFalse(CorpusModerator.objects.exists())

    def test_the_mention_search_does_not_tell_where_a_document_is_filed(self):
        grant(self.colleague, self.document, [P.CRUD])
        query = """
            query ($corpus: ID) {
                searchDocumentsForMention(textSearch: "Lease", corpusId: $corpus) {
                    edges { node { title } }
                }
            }
        """

        def found():
            rows = execute_as(self.colleague, query, corpus=self.gid(self.corpus))
            return len(rows["searchDocumentsForMention"]["edges"])

        self.assertEqual(found(), 0)
        grant(self.colleague, self.corpus, [P.READ])
        self.assertEqual(found(), 1)

    def test_readiness_answers_alike_for_a_hidden_document(self):
        client = APIClient()
        client.force_login(self.colleague)
        for corpus in ("", "?corpus=abc", f"?corpus={self.corpus.pk}"):
            with self.subTest(corpus=corpus):
                hidden, missing = (
                    client.get(f"/api/readiness/documents/{pk}/{corpus}")
                    for pk in (self.document.pk, self.MISSING)
                )
                self.assertEqual(hidden.status_code, missing.status_code)
                self.assertEqual(hidden.json(), missing.json())

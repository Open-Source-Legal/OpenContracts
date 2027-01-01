"""Requests that name a row the caller may not see.

The answer must be the one given for a row that does not exist, and must not
carry anything about the hidden row along.
"""

from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import AnonymousUser, Permission
from django.core.files.base import ContentFile
from django.test import RequestFactory
from walls import barriers

from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import (
    RELATIONSHIP_LABEL,
    TOKEN_LABEL,
    Annotation,
    AnnotationLabel,
    AuthorityNamespace,
    CorpusReference,
    LabelSet,
    Relationship,
)
from opencontractserver.annotations.services import RelationshipService
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ModerationAction,
)
from opencontractserver.corpuses.admin import CorpusAdmin
from opencontractserver.corpuses.models import Corpus, CorpusFolder
from opencontractserver.documents.models import DocumentPath
from opencontractserver.enrichment.constants import (
    LABEL_REF_LAW,
    REF_LAW,
    STATUS_EXTERNAL,
)
from opencontractserver.enrichment.services.authority_namespace_service import (
    AuthorityNamespaceService,
)
from opencontractserver.notifications.models import Notification
from opencontractserver.tasks.doc_tasks import (
    _create_document_processed_notifications,
    _create_document_processing_failed_notification,
)
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.permissioning.test_ethical_walls import (
    EthicalWallCase,
    User,
    enforced,
)
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import UserImport
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.mention_parser import (
    DocumentAddress,
    link_message_to_resources,
)
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

MISSING = 10_000_000


class NamedRowTests(EthicalWallCase):
    """``stranger`` was given nothing."""

    def setUp(self):
        self.admin = User.objects.create_superuser(username="site-admin")

    # -- search -----------------------------------------------------------------
    def test_a_search_does_not_load_the_embedder_of_a_hidden_corpus(self):
        search = """
            query ($corpus: ID, $document: ID) {
                searchConversations(query: "x", corpusId: $corpus, documentId: $document) {
                    totalCount
                }
            }
        """
        store = (
            "opencontractserver.llms.vector_stores.core_conversation_vector_stores"
            ".CoreConversationVectorStore"
        )

        def searched(user, **scope) -> int:
            with patch(store, return_value=Mock(search=Mock(return_value=[]))) as made:
                data = execute_as(user, search, **scope)
            self.assertEqual(data["searchConversations"]["totalCount"], 0)
            return made.call_count

        corpus = {"corpus": to_global_id("CorpusType", self.matter.pk)}
        document = {"document": to_global_id("DocumentType", self.document.pk)}
        for scope in (corpus, document, {**corpus, **document}):
            self.assertEqual(searched(self.owner, **scope), 1)
            for user in (self.stranger, AnonymousUser()):
                self.assertEqual(searched(user, **scope), 0)
        self.assertEqual(
            searched(self.owner, corpus=to_global_id("CorpusType", MISSING)), 0
        )

    # -- mentions ---------------------------------------------------------------
    def test_a_message_links_to_what_its_author_and_its_reader_may_open(self):
        """Its text can name any id and any address."""
        public = Corpus.objects.create(title="Open", creator=self.owner, is_public=True)
        thread = Conversation.objects.create(
            title="Rent",
            chat_with_corpus=public,
            conversation_type="thread",
            creator=self.stranger,
        )
        address = DocumentAddress(str(self.owner.slug), str(self.document.slug))
        for author, count in ((self.stranger, 0), (self.owner, 1)):
            message = ChatMessage.objects.create(
                conversation=thread, msg_type="HUMAN", content="x", creator=author
            )
            counts = link_message_to_resources(
                message,
                {"documents": [address], "annotations": {str(self.annotation.pk)}},
            )
            self.assertEqual(
                (counts["documents_linked"], counts["annotations_linked"]),
                (count, count),
            )
        query = """
            query ($id: ID!) {
                conversation(id: $id) {
                    allMessages {
                        sourceDocument { title }
                        sourceAnnotations { totalCount edges { node { rawText } } }
                    }
                }
            }
        """
        shown = {
            user: execute_as(
                user, query, id=to_global_id("ConversationType", thread.pk)
            )["conversation"]["allMessages"]
            for user in (self.owner, self.stranger)
        }
        nothing = {
            "sourceDocument": None,
            "sourceAnnotations": {"totalCount": 0, "edges": []},
        }
        linked = {
            "sourceDocument": {"title": self.document.title},
            "sourceAnnotations": {
                "totalCount": 1,
                "edges": [{"node": {"rawText": "indemnify"}}],
            },
        }
        self.assertEqual(shown[self.owner], [nothing, linked])
        self.assertEqual(shown[self.stranger], [nothing, nothing])

    # -- folders ----------------------------------------------------------------
    def test_a_folder_of_another_corpus_is_not_found(self):
        move = """
            mutation ($corpus: ID!, $document: ID!, $folder: ID) {
                moveDocumentToFolder(
                    corpusId: $corpus, documentId: $document, folderId: $folder
                ) { ok message }
                moveDocumentsToFolder(
                    corpusId: $corpus, documentIds: [$document], folderId: $folder
                ) { ok message }
            }
        """

        def move_to(folder_pk):
            return execute_as(
                self.owner,
                move,
                corpus=to_global_id("CorpusType", self.matter.pk),
                document=to_global_id("DocumentType", self.document.pk),
                folder=to_global_id("CorpusFolderType", folder_pk),
            )

        own, elsewhere = (
            CorpusFolder.objects.create(
                name="Drafts", corpus=corpus, creator=self.owner
            )
            for corpus in (self.matter, self.other_matter)
        )
        self.assertEqual({row["ok"] for row in move_to(own.pk).values()}, {True})
        refused = move_to(elsewhere.pk)
        self.assertEqual({row["ok"] for row in refused.values()}, {False})
        self.assertEqual(refused, move_to(MISSING))

    # -- filters ----------------------------------------------------------------
    def test_filters_do_not_tell_what_a_hidden_object_uses(self):
        labels = LabelSet.objects.create(title="Private", creator=self.owner)
        label = AnnotationLabel.objects.create(
            text="Public label",
            label_type=TOKEN_LABEL,
            creator=self.owner,
            is_public=True,
        )
        labels.annotation_labels.add(label)
        Corpus.objects.filter(pk=self.matter.pk).update(label_set=labels)
        analyzer = Analyzer.objects.create(
            id="public-analyzer",
            creator=self.owner,
            is_public=True,
            task_name="opencontractserver.tasks.noop",
        )
        AnnotationLabel.objects.filter(pk=label.pk).update(analyzer=analyzer)
        analysis = Analysis.objects.create(
            analyzer=analyzer, analyzed_corpus=self.matter, creator=self.owner
        )
        matches = """
            query ($set: String, $corpus: String, $analysis: String) {
                all: annotationLabels { edges { node { text } } }
                bySet: annotationLabels(usedInLabelsetId: $set) {
                    edges { node { text } }
                }
                byCorpus: annotationLabels(usedInLabelsetForCorpusId: $corpus) {
                    edges { node { text } }
                }
                byAnalysis: annotationLabels(usedInAnalysisIds: $analysis) {
                    edges { node { text } }
                }
                analyzers(usedInAnalysisIds: $analysis) { edges { node { id } } }
            }
        """

        def found(user) -> dict[str, bool]:
            data = execute_as(
                user,
                matches,
                set=to_global_id("LabelSetType", labels.pk),
                corpus=to_global_id("CorpusType", self.matter.pk),
                analysis=to_global_id("AnalysisType", analysis.pk),
            )
            return {name: bool(rows["edges"]) for name, rows in data.items()}

        self.assertEqual(set(found(self.owner).values()), {True})
        self.assertEqual(
            [name for name, hit in found(self.stranger).items() if hit], ["all"]
        )

    # -- analyses ---------------------------------------------------------------
    def test_analysis_logs_are_for_whoever_ran_it(self):
        analysis = Analysis.objects.create(
            analyzer=Analyzer.objects.create(
                id="failing", creator=self.owner, task_name="opencontractserver.noop"
            ),
            analyzed_corpus=self.matter,
            creator=self.owner,
            is_public=True,
            error_message="Failed",
            error_traceback="File /srv/secret.py",
            import_log="Fetched from 10.0.0.4",
        )
        query = """
            query ($id: ID!) {
                analysis(id: $id) { errorMessage errorTraceback importLog }
            }
        """
        gid = to_global_id("AnalysisType", analysis.pk)
        logs = (analysis.error_traceback, analysis.import_log)
        set_permissions_for_obj_to_user(self.admin, self.matter, [P.READ])
        for user, expected in (
            (self.owner, logs),
            (self.admin, logs),
            (self.colleague, (None, None)),
        ):
            shown = execute_as(user, query, id=gid)["analysis"]
            self.assertEqual(shown["errorMessage"], "Failed")
            self.assertEqual((shown["errorTraceback"], shown["importLog"]), expected)

    # -- relationships ------------------------------------------------------------
    def test_relationships_need_the_document_in_the_corpus(self):
        """READ on a corpus and on a document elsewhere is not enough."""
        Relationship.objects.create(
            relationship_label=AnnotationLabel.objects.create(
                text="supports", label_type=RELATIONSHIP_LABEL, creator=self.owner
            ),
            document=self.document,
            corpus=self.other_matter,
            creator=self.owner,
        )
        path = DocumentPath.objects.get(document=self.document)

        def listed() -> tuple[int, int]:
            rows = RelationshipService.get_document_relationships(
                document_id=self.document.pk,
                user=self.owner,
                corpus_id=self.other_matter.pk,
            )
            summary = RelationshipService.get_relationship_summary(
                self.document.pk, self.other_matter.pk, self.owner
            )
            return rows.count(), summary["total"]

        self.assertEqual(listed(), (0, 0))
        DocumentPath.objects.filter(pk=path.pk).update(corpus=self.other_matter)
        self.assertEqual(listed(), (1, 1))

    # -- moderation ---------------------------------------------------------------
    def test_rollback_tells_an_outsider_nothing(self):
        rollback = """
            mutation ($id: ID!) { rollbackModerationAction(actionId: $id) { ok message } }
        """

        def attempt(user, pk):
            gid = to_global_id("ModerationActionType", pk)
            return execute_as(user, rollback, id=gid)["rollbackModerationAction"]

        actions = [
            ModerationAction.objects.create(
                conversation=self.thread,
                moderator=self.owner,
                action_type=kind,
                creator=self.owner,
            )
            for kind in ("lock_thread", "unlock_thread")
        ]
        missing = attempt(self.stranger, MISSING)
        self.assertFalse(missing["ok"])
        for action in actions:
            self.assertEqual(attempt(self.stranger, action.pk), missing)
        latest = self.thread.lock(self.owner, "Done")
        # Only the latest action of its kind can be undone.
        self.assertFalse(attempt(self.owner, actions[0].pk)["ok"])
        self.assertTrue(attempt(self.owner, latest.pk)["ok"])
        self.thread.refresh_from_db()
        self.assertFalse(self.thread.is_locked)

    # -- administration -------------------------------------------------------------
    def test_authority_references_name_only_readable_corpuses(self):
        AuthorityNamespace.objects.create(prefix="zz", display_name="Test code")
        AnnotationLabel.objects.filter(annotation=self.annotation).update(
            text=LABEL_REF_LAW
        )
        self.annotation.refresh_from_db()
        CorpusReference.objects.create(
            corpus=self.matter,
            source_annotation=self.annotation,
            reference_type=REF_LAW,
            canonical_key="zz:1",
            resolution_status=STATUS_EXTERNAL,
            creator=self.owner,
        )

        def sample() -> tuple[int, int]:
            detail = AuthorityNamespaceService.detail(self.admin, "zz")
            assert detail is not None
            return detail.reference_total, len(detail.reference_sample)

        self.assertEqual(sample(), (1, 0))
        for row in (self.matter, self.document):
            set_permissions_for_obj_to_user(self.admin, row, [P.READ])
        self.assertEqual(sample(), (1, 1))

    def test_staff_who_only_view_corpuses_cannot_publish_them(self):
        admin = CorpusAdmin(Corpus, AdminSite())
        staff = User.objects.create_user(username="staff", is_staff=True)

        def offered() -> bool:
            request = RequestFactory().get("/")
            request.user = User.objects.get(pk=staff.pk)
            return "make_public" in admin.get_actions(request)

        for codename, expected in (("view_corpus", False), ("change_corpus", True)):
            staff.user_permissions.add(
                Permission.objects.get(
                    codename=codename, content_type__app_label="corpuses"
                )
            )
            self.assertEqual(offered(), expected, codename)

    # -- own files ------------------------------------------------------------------
    def test_an_import_links_to_its_own_archive(self):
        query = "query ($id: ID!) { userimport(id: $id) { zip } }"
        row = UserImport.objects.create(name="Import", creator=self.owner)
        gid = to_global_id("UserImportType", row.pk)
        self.assertEqual(execute_as(self.owner, query, id=gid)["userimport"]["zip"], "")
        row.zip.save("matter.zip", ContentFile(b"PK"))
        link = execute_as(self.owner, query, id=gid)["userimport"]["zip"]
        self.assertIn("matter", link)


@enforced
class ProcessingNoticeTests(EthicalWallCase):
    """Uploaders and corpus owners hear about a document that they can open."""

    def notified(self) -> int:
        Notification.objects.all().delete()
        _create_document_processing_failed_notification(self.document, "Bad scan")
        _create_document_processed_notifications(
            self.document,
            [
                {
                    "corpus_id": self.matter.pk,
                    "corpus__title": self.matter.title,
                    "corpus__creator_id": self.owner.pk,
                }
            ],
        )
        return Notification.objects.filter(recipient=self.owner).count()

    def test_a_screened_owner_gets_no_title(self):
        self.assertEqual(self.notified(), 2)
        barriers.screen(
            "Conflict", parties=[self.owner], objects=[self.matter], reference="CONF-4"
        )
        self.assertEqual(self.notified(), 0)

    def test_whoever_can_open_the_document_hears_about_it(self):
        """Also through the corpus. Somebody who added a version may have left since."""
        DocumentPath.objects.filter(document=self.document).update(
            creator=self.stranger
        )

        def heard() -> bool:
            self.notified()
            return Notification.objects.filter(recipient=self.stranger).exists()

        self.assertFalse(heard())
        for row in (self.matter, self.document):
            with self.subTest(row=type(row).__name__):
                set_permissions_for_obj_to_user(self.stranger, row, [P.READ])
                self.assertTrue(heard())
                set_permissions_for_obj_to_user(self.stranger, row, [])
        self.assertFalse(heard())


class PageAnnotationTests(EthicalWallCase):
    QUERY = """
        query ($document: ID!, $corpus: ID!, $near: ID) {
            pageAnnotations(
                documentId: $document
                corpusId: $corpus
                pageContainingAnnotationWithId: $near
            ) { pdfPageInfo { currentPage } pageAnnotations { rawText } }
        }
    """

    def page(self, user, document_pk, near) -> SimpleNamespace | None:
        data = execute_as(
            user,
            self.QUERY,
            document=to_global_id("DocumentType", document_pk),
            corpus=to_global_id("CorpusType", self.matter.pk),
            near=to_global_id("AnnotationType", near.pk),
        )["pageAnnotations"]
        return data and SimpleNamespace(
            number=data["pdfPageInfo"]["currentPage"],
            texts=[row["rawText"] for row in data["pageAnnotations"]],
        )

    def test_a_hidden_document_answers_like_a_missing_one(self):
        self.assertIsNone(self.page(self.stranger, self.document.pk, self.annotation))
        self.assertIsNone(self.page(self.stranger, MISSING, self.annotation))
        shown = self.page(self.colleague, self.document.pk, self.annotation)
        assert shown is not None
        self.assertEqual(shown.texts, [self.annotation.raw_text])

    def test_the_corpus_covers_the_documents_in_it(self):
        """READ on the corpus is enough, as in the corpus document list."""
        set_permissions_for_obj_to_user(self.colleague, self.document, [])
        self.assertFalse(self.document.user_can(self.colleague, P.READ))
        shown = self.page(self.colleague, self.document.pk, self.annotation)
        assert shown is not None
        self.assertEqual(shown.texts, [self.annotation.raw_text])

    def test_a_hidden_annotation_does_not_give_away_its_page(self):
        for row in (self.other_matter, self.other_document):
            set_permissions_for_obj_to_user(self.colleague, row, [])
        hidden = Annotation.objects.create(
            raw_text="Elsewhere",
            json={},
            page=7,
            document=self.other_document,
            corpus=self.other_matter,
            creator=self.owner,
        )
        shown = self.page(self.colleague, self.document.pk, hidden)
        assert shown is not None
        self.assertNotIn(shown.number, (hidden.page, hidden.page + 1))

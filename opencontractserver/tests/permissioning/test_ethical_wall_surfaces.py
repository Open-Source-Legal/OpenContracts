"""Ethical walls where access does not come from READ on the document.

``test_ethical_walls.py`` covers the rules every visibility check is built on.
The surfaces here let someone in for another reason: READ on the corpus stands
in for READ on its documents, a moderator or uploader has a right of their own,
or a visitor is let in by the public flag. A wall has to hold on each of them.
"""

import json
import zipfile
from functools import partial
from types import SimpleNamespace
from typing import Any, ClassVar
from uuid import uuid4

from asgiref.sync import async_to_sync, sync_to_async
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from walls import barriers

from config.graphql.schema import schema
from opencontractserver.agents.models import AgentActionResult, AgentConfiguration
from opencontractserver.annotations.models import (
    Annotation,
    AnnotationLabel,
    LabelSet,
    Note,
    StructuralAnnotationSet,
)
from opencontractserver.constants.document_processing import WALLED_INGESTION_ERROR
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
    CorpusModerator,
    ModerationAction,
    ModeratorPermissionChoices,
)
from opencontractserver.conversations.services import ConversationService
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
    CorpusFolder,
    CorpusGroup,
)
from opencontractserver.corpuses.services import (
    CorpusDocumentService,
    CorpusService,
    DocumentLifecycleService,
)
from opencontractserver.document_imports.models import (
    ChunkedUploadKind,
    ChunkedUploadSession,
    ChunkedUploadStatus,
)
from opencontractserver.documents.models import (
    Document,
    DocumentPath,
    DocumentProcessingStatus,
    PendingCorpusImport,
)
from opencontractserver.documents.services import IngestionAdminService
from opencontractserver.documents.services.versions import DocumentVersionService
from opencontractserver.extracts.models import Column, Datacell, Fieldset
from opencontractserver.extracts.services import MetadataService
from opencontractserver.llms.tools.core_tools.corpus_branding import (
    _authorize_icon_regeneration,
)
from opencontractserver.llms.tools.core_tools.multi_corpus import (
    _documents_by_structural_set,
    _resolve_group_document,
)
from opencontractserver.llms.tools.core_tools.notes import (
    aget_notes_for_document_corpus,
    asearch_document_notes,
)
from opencontractserver.llms.tools.pydantic_ai_tools import _check_user_permissions
from opencontractserver.mcp.tools import search_corpus
from opencontractserver.shared.services.authorization.corpuses import active_paths
from opencontractserver.tasks.export_tasks_v2 import build_corpus_v2_zip
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.permissioning.test_ethical_walls import (
    EthicalWallCase,
    enforced,
)
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user
from opencontractserver.worker_uploads.models import (
    CorpusAccessToken,
    UploadStatus,
    WorkerAccount,
    WorkerDocumentUpload,
)

User = get_user_model()


class SurfaceCase(EthicalWallCase):
    """The matter gains a second document and a metadata schema."""

    sibling: ClassVar[Document]
    column: ClassVar[Column]

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        source = Document.objects.create(title="Engagement letter", creator=cls.owner)
        cls.sibling, _, _ = cls.matter.add_document(document=source, user=cls.owner)
        cls.matter.label_set = LabelSet.objects.create(
            title="Labels", creator=cls.owner
        )
        cls.matter.save()
        fieldset = Fieldset.objects.create(
            name="Schema", description="", corpus=cls.matter, creator=cls.owner
        )
        cls.column = Column.objects.create(
            name="Counterparty",
            fieldset=fieldset,
            data_type="STRING",
            output_type="string",
            is_manual_entry=True,
            creator=cls.owner,
        )
        for document in (cls.document, cls.sibling):
            Datacell.objects.create(
                column=cls.column,
                document=document,
                data={"value": document.title},
                data_definition="string",
                creator=cls.owner,
            )

    def metadata_documents(self, user) -> set[int]:
        return set(
            MetadataService.get_documents_metadata_batch(
                user, [self.document.pk, self.sibling.pk], self.matter.pk
            )
        )


@enforced
class CorpusMembershipTests(SurfaceCase):
    """One document of a readable corpus is walled off from ``conflicted``."""

    def setUp(self):
        self.both = {self.document.pk, self.sibling.pk}
        self.wall = barriers.screen(
            "Privileged memo", parties=[self.conflicted], objects=[self.document]
        )

    def test_metadata_grid(self):
        self.assertEqual(self.metadata_documents(self.conflicted), {self.sibling.pk})
        self.assertEqual(self.metadata_documents(self.colleague), self.both)

    def file_article(self) -> Document:
        article = Document.objects.create(
            title="Readme.CAML", file_type="text/markdown", creator=self.owner
        )
        with self.captureOnCommitCallbacks(execute=True):
            filed, _, path = self.matter.add_document(document=article, user=self.owner)
            path.path = "Readme.CAML"
            path.save(update_fields=["path"])
        return filed

    def test_article_listing(self):
        filed = self.file_article()

        def articles(user):
            return list(
                CorpusDocumentService.get_corpus_caml_articles(user, self.matter)
            )

        self.assertEqual(articles(self.conflicted), [filed])
        self.wall.protect(filed)
        self.assertEqual(articles(self.conflicted), [])
        self.assertEqual(articles(self.colleague), [filed])

    def test_front_page(self):
        """The corpus points to its article, which does not ask who may read it."""
        filed = self.file_article()
        query = "query($id: ID!) { corpus(id: $id) { readmeCamlDocument { id } } }"

        def front_page(user):
            corpus = to_global_id("CorpusType", self.matter.pk)
            return execute_as(user, query, id=corpus)["corpus"]["readmeCamlDocument"]

        shown = {"id": to_global_id("DocumentType", filed.pk)}
        self.assertEqual(front_page(self.conflicted), shown)
        self.wall.protect(filed)
        self.assertIsNone(front_page(self.conflicted))
        self.assertEqual(front_page(self.colleague), shown)

    def test_agent_results(self):
        agent = AgentConfiguration.objects.create(
            name="Summarizer",
            description="",
            system_instructions="Summarize.",
            scope="GLOBAL",
            creator=self.owner,
        )
        action = CorpusAction.objects.create(
            name="Summarize",
            corpus=self.matter,
            agent_config=agent,
            task_instructions="Summarize the document.",
            trigger="add_document",
            creator=self.owner,
        )
        thread = Conversation.objects.create(
            title="On the memo",
            creator=self.owner,
            conversation_type=ConversationTypeChoices.THREAD,
            chat_with_corpus=self.matter,
            chat_with_document=self.document,
        )

        def result(creator, **about):
            return AgentActionResult.objects.create(
                corpus_action=action,
                creator=creator,
                agent_response="The memo says ...",
                **about,
            )

        on_memo = result(self.owner, document=self.document)
        on_letter = result(self.owner, document=self.sibling)
        # Asked for by the screened user before the wall went up.
        on_thread = result(self.conflicted, triggering_conversation=thread)

        def listed(user):
            return set(AgentActionResult.objects.visible_to_user(user))

        self.assertEqual(listed(self.conflicted), {on_letter})
        self.assertEqual(listed(self.colleague), {on_memo, on_letter, on_thread})

    def test_documents_reached_through_a_corpus_group(self):
        group = CorpusGroup.objects.create(title="Litigation", creator=self.owner)
        group.corpora.add(self.matter)
        for user in (self.conflicted, self.colleague):
            set_permissions_for_obj_to_user(user, group, [P.READ], is_new=True)

        def resolve(user, document):
            return _resolve_group_document(group.slug, document.pk, user.pk)[0]

        with self.assertRaisesMessage(ValueError, "not available"):
            resolve(self.conflicted, self.document)
        self.assertEqual(resolve(self.conflicted, self.sibling), self.sibling)
        self.assertEqual(resolve(self.colleague, self.document), self.document)

    def test_shared_parser_output_does_not_name_the_document(self):
        """Copies of one file share a parse. A hit names a copy the user may see."""
        shared = StructuralAnnotationSet.objects.create(
            content_hash="walled-copy", creator=self.owner
        )
        for document in (self.document, self.sibling):
            document.structural_annotation_set = shared
            document.save()
        Annotation.objects.create(
            raw_text="Force majeure applies",
            json={},
            page=1,
            annotation_label=AnnotationLabel.objects.create(
                text="paragraph", label_type="TOKEN_LABEL", creator=self.owner
            ),
            creator=self.owner,
            structural=True,
            structural_set=shared,
        )

        def named(user):
            hits = search_corpus(
                str(self.matter.slug),
                "Force majeure",
                granularity="passage",
                user=user,
            )["results"]
            return {hit["document_slug"] for hit in hits}

        def cited(user):
            by_set = _documents_by_structural_set({shared.pk}, self.matter.pk, user)
            return by_set[shared.pk]

        # The walled copy sorts first, so it is the one an open search names.
        self.assertLess(str(self.document.slug), str(self.sibling.slug))
        self.assertEqual(named(self.colleague), {self.document.slug})
        self.assertEqual(named(self.conflicted), {self.sibling.slug})
        self.assertEqual(cited(self.conflicted), self.sibling)

    def test_corpus_exports(self):
        def exported(user) -> dict[str, Any]:
            with build_corpus_v2_zip(self.matter.pk, user) as buffer:
                with zipfile.ZipFile(buffer) as archive:
                    return json.loads(archive.read("data.json"))

        for user, documents in (
            (self.conflicted, [self.sibling]),
            (self.colleague, [self.document, self.sibling]),
        ):
            with self.subTest(user=user.username):
                data = exported(user)
                names = {f"document_{doc.pk}.placeholder" for doc in documents}
                self.assertEqual(set(data["annotated_docs"]), names)
                self.assertEqual(
                    {row["document_ref"] for row in data["document_paths"]}, names
                )
                self.assertEqual(
                    {
                        cell["document_ref"]
                        for cell in data["metadata_schema"]["datacells"]
                    },
                    names,
                )

    def test_readiness_endpoint(self):
        def status(user):
            self.client.force_login(user)
            return self.client.get(
                f"/api/readiness/documents/{self.document.pk}/",
                {"corpus": self.matter.pk},
            ).status_code

        self.assertEqual(status(self.conflicted), 404)
        self.assertEqual(status(self.colleague), 200)

    def test_the_first_uploader_cannot_replace_the_document(self):
        path = active_paths(self.matter.pk).get(document=self.document)
        self.assertTrue(DocumentVersionService.can_replace_document(self.owner, path))
        self.wall.add_parties(self.owner)
        self.assertFalse(DocumentVersionService.can_replace_document(self.owner, path))
        self.assertTrue(
            DocumentVersionService.can_replace_document(self.colleague, path)
        )


@enforced
class LegalHoldTests(EthicalWallCase):
    """A hold leaves READ. What only the creator may do is a change all the same."""

    def hold(self):
        hold = barriers.hold(
            "Litigation hold",
            objects=[self.matter],
            permissions=["corpuses.update_corpus"],
        )
        self.assertTrue(self.matter.user_can(self.owner, P.READ))
        return hold

    def test_the_creator_cannot_replace_the_article_or_the_icon(self):
        def attempts():
            return (
                CorpusService.update_description(self.owner, self.matter, "# New"),
                CorpusService.update_icon(
                    self.owner, self.matter, image_bytes=b"png", extension="png"
                ),
            )

        hold = self.hold()
        for result in attempts():
            self.assertIn("permission", result.error)
        hold.delete()
        for result in attempts():
            self.assertTrue(result.ok, result.error)

    def test_no_new_logo_is_made_for_the_creator(self):
        """Refused before the image is paid for."""
        hold = self.hold()
        with self.assertRaisesRegex(PermissionError, "Only the corpus creator"):
            _authorize_icon_regeneration(self.matter.pk, self.owner.pk)
        hold.delete()
        corpus, _user = _authorize_icon_regeneration(self.matter.pk, self.owner.pk)
        self.assertEqual(corpus, self.matter)

    def test_the_creator_cannot_have_the_vectors_replaced(self):
        def attempt():
            result = schema.execute_sync(
                """mutation ($id: String!) {
                    reEmbedCorpus(corpusId: $id, newEmbedder: "no.such.Embedder") {
                        ok message
                    }
                }""",
                variable_values={"id": to_global_id("CorpusType", self.matter.pk)},
                context_value=SimpleNamespace(user=self.owner, META={}),
            )
            self.assertIsNone(result.errors)
            assert result.data is not None
            return result.data["reEmbedCorpus"]["message"]

        hold = self.hold()
        self.assertEqual(attempt(), "Corpus not found")
        hold.delete()
        self.assertIn("no.such.Embedder", attempt())


@enforced
class PermanentDeletionTests(SurfaceCase):
    """DELETE on the corpus does not reach past a wall around the document."""

    def setUp(self):
        self.matter.remove_document(document=self.document, user=self.owner)

    def delete(self, user):
        return DocumentLifecycleService.permanently_delete_document(
            user, self.document, self.matter
        )

    def test_a_legal_hold_keeps_the_document_in_the_trash(self):
        hold = barriers.hold(
            "Litigation hold",
            objects=[self.document],
            permissions=["documents.remove_document"],
        )
        ok, error = self.delete(self.owner)
        self.assertFalse(ok)
        self.assertIn("permission", error)

        deleted, error = DocumentLifecycleService.empty_trash(self.owner, self.matter)
        self.assertEqual(deleted, 0)
        self.assertIn(f"Document {self.document.pk}", error)
        self.assertTrue(Document.objects.filter(pk=self.document.pk).exists())

        hold.delete()
        self.assertEqual(
            DocumentLifecycleService.empty_trash(self.owner, self.matter), (1, "")
        )
        self.assertFalse(Document.objects.filter(pk=self.document.pk).exists())

    def test_a_screened_user_cannot_destroy_what_they_cannot_see(self):
        barriers.screen("Memo", parties=[self.conflicted], objects=[self.document])
        self.assertFalse(self.delete(self.conflicted)[0])
        self.assertTrue(self.delete(self.colleague)[0])


@enforced
class FilingTests(SurfaceCase):
    """Moving and trashing by ID, singly and in bulk, in a corpus one may edit."""

    MOVE = """
        mutation ($c: ID!, $d: ID!, $f: ID) {
            moveDocumentToFolder(corpusId: $c, documentId: $d, folderId: $f) {
                ok message
            }
        }
    """
    MOVE_ALL = """
        mutation ($c: ID!, $d: [ID]!, $f: ID) {
            moveDocumentsToFolder(corpusId: $c, documentIds: $d, folderId: $f) {
                ok message movedCount
            }
        }
    """
    TRASH_ALL = """
        mutation ($c: String!, $d: [String]!) {
            removeDocumentsFromCorpus(corpusId: $c, documentIdsToRemove: $d) {
                ok message
            }
        }
    """

    def setUp(self):
        self.folder = CorpusFolder.objects.create(
            name="Pleadings", corpus=self.matter, creator=self.owner
        )

    def send(self, query, documents, user=None, folder=None):
        ids = [to_global_id("DocumentType", document.pk) for document in documents]
        variables = {
            "c": to_global_id("CorpusType", self.matter.pk),
            "d": ids[0] if query is self.MOVE else ids,
        }
        if query is not self.TRASH_ALL:
            folder = folder or self.folder
            variables["f"] = to_global_id("CorpusFolderType", folder.pk)
        [result] = execute_as(user or self.conflicted, query, **variables).values()
        return result

    def place(self, document):
        """The folder and state of a document in the matter."""
        path = DocumentPath.objects.get(
            corpus=self.matter, document=document, is_current=True
        )
        return path.folder, path.is_deleted

    def test_a_walled_document_stays_where_it_is(self):
        barriers.screen("Memo", parties=[self.conflicted], objects=[self.document])
        elsewhere = self.other_document
        for query in (self.MOVE_ALL, self.TRASH_ALL):
            with self.subTest(trash=query is self.TRASH_ALL):
                walled, unfiled = (
                    self.send(query, [document])
                    for document in (self.document, elsewhere)
                )
                self.assertEqual(self.place(self.document), (None, False))
                # Nor does the answer tell that the document is in the corpus.
                self.assertEqual(
                    walled["message"].replace(str(self.document.pk), "ID"),
                    unfiled["message"].replace(str(elsewhere.pk), "ID"),
                )
        with self.subTest("single"):
            self.assertEqual(
                self.send(self.MOVE, [self.document]),
                {"ok": False, "message": "Document not found"},
            )
        # One walled document stops a move, which is all or nothing.
        both = [self.document, self.sibling]
        self.assertFalse(self.send(self.MOVE_ALL, both)["ok"])
        self.assertEqual(self.place(self.sibling), (None, False))
        self.assertIn("removed 1", self.send(self.TRASH_ALL, both)["message"])
        self.assertEqual(self.place(self.sibling), (None, True))
        self.assertEqual(self.place(self.document), (None, False))

    def test_a_document_on_hold_can_still_be_filed(self):
        """A legal hold keeps the document. Filing it changes the corpus."""
        barriers.hold(
            "Litigation hold",
            objects=[self.document],
            permissions=["documents.update_document", "documents.remove_document"],
        )
        self.assertTrue(self.send(self.MOVE_ALL, [self.document])["ok"])
        self.assertTrue(self.send(self.TRASH_ALL, [self.document])["ok"])
        self.assertEqual(self.place(self.document)[1], True)

    def test_an_editor_moves_what_the_corpus_shows_them(self):
        """Moving takes UPDATE on the corpus, and no grant on the document."""
        for query, rights, ok in (
            (self.MOVE, [P.READ], False),
            (self.MOVE, [P.READ, P.UPDATE], True),
            (self.MOVE_ALL, [P.READ, P.UPDATE], True),
        ):
            with self.subTest(single=query is self.MOVE, rights=rights):
                set_permissions_for_obj_to_user(self.stranger, self.matter, rights)
                folder = CorpusFolder.objects.create(
                    name=f"Folder {ok} {len(query)}",
                    corpus=self.matter,
                    creator=self.owner,
                )
                result = self.send(query, [self.sibling], self.stranger, folder)
                self.assertEqual(result["ok"], ok, result)
                self.assertEqual(self.place(self.sibling)[0] == folder, ok)


@enforced
class ModerationTests(EthicalWallCase):
    """Running a discussion is a right of its own. A wall takes it away as well."""

    moderator: ClassVar[Any]
    admin: ClassVar[Any]

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        cls.moderator = User.objects.create_user(username="wall-moderator")
        cls.admin = User.objects.create_superuser(username="wall-mod-admin")
        CorpusModerator.objects.create(
            corpus=cls.matter,
            user=cls.moderator,
            permissions=[ModeratorPermissionChoices.LOCK_THREADS.value],
            creator=cls.owner,
        )

    def test_a_screen_ends_every_moderation_right(self):
        action = self.thread.lock(self.owner, "heated")
        moderators = (self.owner, self.moderator, self.admin)

        def rights(user):
            thread = Conversation.objects.get(pk=self.thread.pk)
            return (
                thread.can_moderate(user, "lock"),
                self.matter.user_can_moderate(user),
                action.user_can(user, P.READ),
                ConversationService.moderation_history(
                    ModerationAction.objects.all(), user
                )
                .filter(pk=action.pk)
                .exists(),
            )

        for user in moderators:
            with self.subTest(before=user.username):
                self.assertEqual(rights(user), (True,) * 4)
        barriers.screen("Conflict", parties=moderators, objects=[self.matter])
        for user in moderators:
            with self.subTest(after=user.username):
                self.assertEqual(rights(user), (False,) * 4)
                result = ConversationService.moderate(user, self.thread.pk, "unlock")
                self.assertFalse(result.ok)

    def test_an_orphaned_action_is_still_for_site_administrators(self):
        orphan = ModerationAction.objects.create(
            action_type="lock_thread", moderator=self.owner, creator=self.owner
        )
        self.assertTrue(orphan.user_can(self.admin, P.READ))
        self.assertFalse(orphan.user_can(self.owner, P.READ))

    def test_a_screened_author_cannot_edit_a_message(self):
        message = ChatMessage.objects.create(
            conversation=self.thread, creator=self.admin, msg_type="HUMAN", content="x"
        )

        def editable():
            return ConversationService.get_message_for_edit(self.admin, message.pk)

        self.assertEqual(editable(), message)
        barriers.screen("Conflict", parties=[self.admin], objects=[self.matter])
        self.assertIsNone(editable())

    def test_replies_on_a_public_matter_do_not_notify_screened_users(self):
        Corpus.objects.filter(pk=self.matter.pk).update(is_public=True)
        thread = Conversation.objects.get(pk=self.thread.pk)
        everyone = {self.colleague.pk, self.conflicted.pk, self.stranger.pk}

        def readers():
            return ConversationService.filter_readers(thread, everyone)

        self.assertEqual(readers(), everyone)
        barriers.screen("Conflict", parties=[self.conflicted], objects=[self.matter])
        self.assertEqual(readers(), everyone - {self.conflicted.pk})


INGESTION_LISTS = """
{
  adminDocumentIngestion {
    totalCount
    items { id title creatorUsername creatorEmail processingStatus processingError }
  }
  adminWorkerUploads {
    totalCount
    items { corpusId corpusTitle status errorMessage fileName workerAccountName }
  }
  adminCorpusImports {
    totalCount
    items { corpusId corpusTitle creatorUsername status }
  }
  adminBulkImportSessions {
    totalCount
    items { kind filename creatorUsername status errorMessage targetCorpusId }
  }
}
"""


class IngestionListTests(EthicalWallCase):
    """Superusers watch the ingestion of every matter, also of a walled one.

    Each list has a row about the matter and one about the other matter.
    """

    admin: ClassVar[Any]

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        cls.admin = User.objects.create_superuser(username="wall-admin")
        User.objects.filter(pk=cls.owner.pk).update(email="owner@acme.example")
        Document.objects.update(
            processing_status=DocumentProcessingStatus.FAILED,
            processing_error="Cannot parse Acme.pdf",
        )
        # A document in a corpus is a copy. Its original is in the list as well.
        shown = [cls.document, cls.other_document]
        Document.objects.exclude(pk__in=[row.pk for row in shown]).exclude(
            corpus_copies__in=shown
        ).delete()
        worker = WorkerAccount.create_with_user(name="Scanner", creator=cls.admin)
        for matter in (cls.matter, cls.other_matter):
            token, _key = CorpusAccessToken.create_token(
                worker_account=worker, corpus=matter
            )
            WorkerDocumentUpload.objects.create(
                corpus=matter,
                corpus_access_token=token,
                status=UploadStatus.FAILED,
                error_message="Cannot parse Acme.pdf",
                file="uploads/Acme.pdf",
            )
            PendingCorpusImport.objects.create(
                import_run_id=uuid4(), corpus=matter, creator=cls.owner
            )
            for kind, name, reference in (
                (ChunkedUploadKind.ZIP_TO_CORPUS, "corpus_id", str(matter.pk)),
                (
                    ChunkedUploadKind.DOCUMENTS_ZIP,
                    "add_to_corpus_id",
                    to_global_id("CorpusType", matter.pk),
                ),
            ):
                ChunkedUploadSession.objects.create(
                    creator=cls.owner,
                    kind=kind,
                    filename="Acme.zip",
                    total_size=1,
                    chunk_size=1,
                    total_chunks=1,
                    status=ChunkedUploadStatus.FAILED,
                    error_message="Cannot unpack Acme.zip",
                    metadata={name: reference},
                )

    def lists(self) -> dict[str, list[dict]]:
        result = schema.execute_sync(
            INGESTION_LISTS, context_value=SimpleNamespace(user=self.admin)
        )
        assert result.errors is None and result.data is not None, result.errors
        for page in result.data.values():
            self.assertEqual(page["totalCount"], len(page["items"]))
        return {name: page["items"] for name, page in result.data.items()}

    def assert_named(self, lists, *, hidden: int) -> None:
        """Half of every list is about the matter: those rows, or none, are hidden."""
        for name, fields in (
            ("adminDocumentIngestion", ("title", "creatorUsername", "creatorEmail")),
            ("adminWorkerUploads", ("corpusTitle", "fileName")),
            ("adminCorpusImports", ("corpusTitle", "creatorUsername")),
            ("adminBulkImportSessions", ("filename", "creatorUsername")),
        ):
            rows = lists[name]
            for field in fields:
                with self.subTest(name=name, field=field):
                    blank = [row for row in rows if row[field] is None]
                    self.assertEqual(len(blank), len(rows) // 2 * hidden)

    @enforced
    def test_a_wall_hides_whose_matter_a_row_is_about(self):
        everything = self.lists()
        self.assertEqual(
            {name: len(rows) for name, rows in everything.items()},
            {
                "adminDocumentIngestion": 4,
                "adminWorkerUploads": 2,
                "adminCorpusImports": 2,
                "adminBulkImportSessions": 4,
            },
        )
        self.assert_named(everything, hidden=0)
        self.assertNotIn(WALLED_INGESTION_ERROR, json.dumps(everything))

        barriers.screen("Conflict", parties=[self.admin], objects=[self.matter])
        lists = self.lists()
        self.assert_named(lists, hidden=1)
        for name, field in (
            ("adminDocumentIngestion", "processingError"),
            ("adminWorkerUploads", "errorMessage"),
            ("adminBulkImportSessions", "errorMessage"),
        ):
            with self.subTest(name=name):
                errors = [row[field] for row in lists[name]]
                self.assertEqual(errors.count(WALLED_INGESTION_ERROR), len(errors) // 2)

        # The rows stay, and say how far they got.
        for name, field in (
            ("adminDocumentIngestion", "processingStatus"),
            ("adminWorkerUploads", "status"),
            ("adminCorpusImports", "status"),
            ("adminBulkImportSessions", "status"),
        ):
            self.assertEqual(
                [row[field] for row in lists[name]],
                [row[field] for row in everything[name]],
            )
        walled = [
            row
            for rows in lists.values()
            for row in rows
            if WALLED_INGESTION_ERROR in row.values()
            or row.get("corpusId") == self.matter.pk
        ]
        self.assertEqual(len(walled), 6)
        for secret in ("Acme", "Complaint", self.owner.username, "owner@"):
            self.assertNotIn(secret, json.dumps(walled))

    @enforced
    def test_a_wall_around_one_document_hides_its_upload(self):
        WorkerDocumentUpload.objects.filter(corpus=self.matter).update(
            result_document=self.document
        )
        barriers.screen("Conflict", parties=[self.admin], objects=[self.document])
        lists = self.lists()
        upload = next(
            row
            for row in lists["adminWorkerUploads"]
            if row["corpusId"] == self.matter.pk
        )
        self.assertIsNone(upload["fileName"])
        self.assertEqual(upload["errorMessage"], WALLED_INGESTION_ERROR)
        self.assertEqual(upload["corpusTitle"], self.matter.title)

    @enforced
    def test_an_original_counts_as_walled_only_outside_every_corpus(self):
        copy, _, _ = self.matter.add_document(
            document=self.other_document, user=self.owner
        )
        barriers.screen("Conflict", parties=[self.admin], objects=[self.matter])
        original = self.document.source_document_id
        asked = [self.document.pk, original, self.other_document.pk, copy.pk, None]
        self.assertEqual(
            IngestionAdminService.behind_wall(self.admin, Document, asked),
            {self.document.pk, original, copy.pk},
        )

    @enforced
    def test_a_session_is_about_the_corpus_that_its_kind_reads(self):
        barriers.screen("Conflict", parties=[self.admin], objects=[self.matter])
        ChunkedUploadSession.objects.update(
            metadata={
                "corpus_id": str(self.other_matter.pk),
                "add_to_corpus_id": str(self.matter.pk),
            }
        )
        named = {
            row["kind"]: row["filename"]
            for row in self.lists()["adminBulkImportSessions"]
        }
        self.assertEqual(
            named,
            {
                ChunkedUploadKind.ZIP_TO_CORPUS: "Acme.zip",
                ChunkedUploadKind.DOCUMENTS_ZIP: None,
            },
        )

    @enforced
    def test_a_session_with_an_unreadable_reference_is_listed(self):
        barriers.screen("Conflict", parties=[self.admin], objects=[self.matter])
        for metadata in (
            {},
            {"corpus_id": "not a corpus", "add_to_corpus_id": ["nor this"]},
        ):
            ChunkedUploadSession.objects.update(metadata=metadata)
            self.assertEqual(len(self.lists()["adminBulkImportSessions"]), 4)

    def test_without_enforcement_nothing_is_hidden_or_looked_up(self):
        barriers.screen("Conflict", parties=[self.admin], objects=[self.matter])
        self.assert_named(self.lists(), hidden=0)
        with self.assertNumQueries(0):
            IngestionAdminService.behind_wall(self.admin, Corpus, [self.matter.pk])


@enforced
class PublicMatterTests(SurfaceCase):
    """A restricted wall shuts out visitors, whatever the public flags say."""

    def setUp(self):
        for rows in (
            Corpus.objects.filter(pk=self.matter.pk),
            Document.objects.filter(pk__in=[self.document.pk, self.sibling.pk]),
        ):
            rows.update(is_public=True)
        cache.clear()
        self.addCleanup(cache.clear)

    def restrict(self, row):
        barriers.restrict(f"Only {row}", parties=[self.colleague], objects=[row])

    def tool_check(self, **scope):
        deps = {"user_id": None, "document_id": None, "corpus_id": None, **scope}
        context: Any = SimpleNamespace(deps=SimpleNamespace(**deps))
        return async_to_sync(_check_user_permissions)(context)

    def test_sitemap(self):
        self.restrict(self.document)
        sitemap = self.client.get("/sitemap.xml").content.decode()
        self.assertIn(f"/d/{self.sibling.slug}<", sitemap)
        self.assertNotIn(f"/d/{self.document.slug}<", sitemap)

    def test_metadata(self):
        visitor = AnonymousUser()

        def columns():
            return list(
                MetadataService.get_corpus_metadata_columns(visitor, self.matter.pk)
            )

        self.restrict(self.document)
        self.assertEqual(self.metadata_documents(visitor), {self.sibling.pk})
        self.assertEqual(columns(), [self.column])
        self.restrict(self.matter)
        self.assertEqual(self.metadata_documents(visitor), set())
        self.assertEqual(columns(), [])

    def test_agent_tools(self):
        for row, scope in (
            (self.document, {"document_id": self.document.pk}),
            (self.matter, {"corpus_id": self.matter.pk}),
        ):
            with self.subTest(scope=scope):
                self.assertIsNone(self.tool_check(**scope))
                self.restrict(row)
                with self.assertRaisesMessage(PermissionError, "Anonymous access"):
                    self.tool_check(**scope)


@enforced
class NoteToolTests(EthicalWallCase):
    async def test_the_tools_work_in_a_process_that_has_looked_nothing_up_yet(self):
        """A query on the event loop fails, also the first one for a content type."""
        await Note.objects.acreate(
            document=self.document, title="Rent", content="Rent", creator=self.owner
        )
        document = self.document.pk
        for tool in (
            partial(aget_notes_for_document_corpus, document),
            partial(asearch_document_notes, document, "Rent"),
        ):
            with self.subTest(tool.func.__name__):
                ContentType.objects.clear_cache()
                found = await tool(user_id=self.owner.pk)
                self.assertEqual([note["title"] for note in found], ["Rent"])
        await sync_to_async(barriers.screen)(
            "Screen", parties=[self.owner], objects=[self.document]
        )
        self.assertEqual(await tool(user_id=self.owner.pk), [])


class DormantCostTests(EthicalWallCase):
    """With enforcement off, asking about a row's matter does not load it."""

    def test_authorship_is_decided_without_a_query(self):
        note = Note.objects.create(
            title="Mine",
            content="",
            creator=self.owner,
            document=self.document,
            corpus=self.matter,
        )
        note = Note.objects.get(pk=note.pk)
        thread = Conversation.objects.get(pk=self.thread.pk)
        with self.assertNumQueries(0):
            self.assertTrue(note.user_can(self.owner, P.UPDATE))
        with self.assertNumQueries(1):  # Which of their threads they have lost.
            self.assertTrue(thread.can_moderate(self.owner))

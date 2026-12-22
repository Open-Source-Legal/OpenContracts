"""Ethical walls where access does not come from READ on the document.

``test_ethical_walls.py`` covers the rules every visibility check is built on.
The surfaces here let someone in for another reason: READ on the corpus stands
in for READ on its documents, a moderator or uploader has a right of their own,
or a visitor is let in by the public flag. A wall has to hold on each of them.
"""

import json
import zipfile
from types import SimpleNamespace
from typing import Any, ClassVar

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from walls import barriers

from opencontractserver.agents.models import AgentActionResult, AgentConfiguration
from opencontractserver.annotations.models import (
    Annotation,
    AnnotationLabel,
    LabelSet,
    Note,
    StructuralAnnotationSet,
)
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
    CorpusModerator,
    ModerationAction,
    ModeratorPermissionChoices,
)
from opencontractserver.conversations.services import ConversationService
from opencontractserver.corpuses.models import Corpus, CorpusAction, CorpusGroup
from opencontractserver.corpuses.services import (
    CorpusDocumentService,
    DocumentLifecycleService,
    FolderDocumentService,
)
from opencontractserver.documents.models import Document
from opencontractserver.extracts.models import Column, Datacell, Fieldset
from opencontractserver.extracts.services import MetadataService
from opencontractserver.llms.tools.core_tools.multi_corpus import (
    _documents_by_structural_set,
    _resolve_group_document,
)
from opencontractserver.llms.tools.pydantic_ai_tools import _check_user_permissions
from opencontractserver.mcp.tools import search_corpus
from opencontractserver.shared.services.authorization.corpuses import (
    active_paths,
    can_replace_document,
)
from opencontractserver.shared.services.authorization.discussions import (
    can_read_action,
    moderation_history,
)
from opencontractserver.tasks.export_tasks_v2 import build_corpus_v2_zip
from opencontractserver.tests.permissioning.test_ethical_walls import (
    EthicalWallCase,
    enforced,
)
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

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

    def test_folder_listings(self):
        def listed(user):
            ids = FolderDocumentService.get_folder_document_ids(user, self.matter.pk)
            rows = FolderDocumentService.get_folder_documents(user, self.matter.pk)
            self.assertEqual(set(rows.values_list("pk", flat=True)), ids)
            return ids

        self.assertEqual(listed(self.conflicted), {self.sibling.pk})
        self.assertEqual(listed(self.colleague), self.both)

    def test_metadata_grid(self):
        self.assertEqual(self.metadata_documents(self.conflicted), {self.sibling.pk})
        self.assertEqual(self.metadata_documents(self.colleague), self.both)

    def test_article_listing(self):
        article = Document.objects.create(
            title="Readme.CAML", file_type="text/markdown", creator=self.owner
        )
        filed, _, _ = self.matter.add_document(document=article, user=self.owner)

        def articles(user):
            return list(
                CorpusDocumentService.get_corpus_caml_articles(user, self.matter)
            )

        self.assertEqual(articles(self.conflicted), [filed])
        self.wall.protect(filed)
        self.assertEqual(articles(self.conflicted), [])
        self.assertEqual(articles(self.colleague), [filed])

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
        self.assertTrue(can_replace_document(self.owner, path))
        self.wall.add_parties(self.owner)
        self.assertFalse(can_replace_document(self.owner, path))
        self.assertTrue(can_replace_document(self.colleague, path))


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
                can_read_action(ModerationAction.objects.get(pk=action.pk), user),
                moderation_history(ModerationAction.objects.all(), user)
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
        self.assertTrue(can_read_action(orphan, self.admin))
        self.assertFalse(can_read_action(orphan, self.owner))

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
            self.assertTrue(thread.can_moderate(self.owner))

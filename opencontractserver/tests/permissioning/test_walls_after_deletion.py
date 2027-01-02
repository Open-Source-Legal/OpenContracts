"""A wall around a corpus stays up around what outlives the corpus."""

from typing import Any, ClassVar

from django.apps import apps
from django.db import transaction
from django.db.models import SET_NULL
from walls import barriers
from walls.models import AuditEvent, Wall

from opencontractserver.agents.memory import _get_or_create_document
from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import LabelSet, Note
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
    ModerationAction,
    ModerationActionType,
)
from opencontractserver.conversations.services.conversation_service import (
    ConversationService,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import (
    CorpusDocumentService,
    CorpusService,
    DocumentLifecycleService,
)
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.documents.services import DocumentVersionService
from opencontractserver.documents.versioning import import_document
from opencontractserver.extracts.models import Extract, Fieldset
from opencontractserver.shared.services.authorization import wall_cover
from opencontractserver.shared.services.base import BaseService
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.permissioning.test_ethical_walls import (
    EthicalWallCase,
    User,
    enforced,
)
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user


class SurvivorCase(EthicalWallCase):
    """What ``conflicted`` made in the matter, or was given a right to of its own."""

    mine: ClassVar[dict[str, Any]]

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        mine = {"creator": cls.conflicted}
        trashed, _, _ = cls.matter.add_document(
            document=Document.objects.create(title="Draft", creator=cls.owner),
            user=cls.owner,
        )
        cls.matter.remove_document(document=trashed, user=cls.owner)
        set_permissions_for_obj_to_user(cls.conflicted, trashed, [P.CRUD])
        thread = Conversation.objects.create(
            title="Mine",
            conversation_type=ConversationTypeChoices.THREAD,
            chat_with_corpus=cls.matter,
            **mine,
        )
        chat = Conversation.objects.create(
            title="Private", chat_with_corpus=cls.matter, **mine
        )
        schema = Fieldset.objects.create(name="Terms", **mine)
        extract = Extract.objects.create(
            name="Run", fieldset=schema, corpus=cls.matter, **mine
        )
        labels = LabelSet.objects.create(title="Labels", corpus=cls.matter, **mine)
        cls.mine = {
            "document": cls.document,
            "trashed": trashed,
            "thread": thread,
            "chat": chat,
            "message": ChatMessage.objects.create(
                conversation=thread, msg_type="HUMAN", content="Hm", **mine
            ),
            "extract": extract,
            "analysis": Analysis.objects.create(
                analyzer=Analyzer.objects.create(
                    id="survivor", task_name="not.used", **mine
                ),
                analyzed_corpus=cls.matter,
                **mine,
            ),
            "labels": labels,
            "note": Note.objects.create(
                title="My note", document=cls.document, corpus=cls.matter, **mine
            ),
        }

    def delete_the_matter(self) -> None:
        corpus = Corpus.objects.get(pk=self.matter.pk)
        result = CorpusService.delete_corpus(self.owner, corpus)
        self.assertTrue(result.ok, result.error)

    def assert_mine(self, open_to_me: bool) -> None:
        for name, row in self.mine.items():
            row = type(row).objects.get(pk=row.pk)
            with self.subTest(name):
                self.assertEqual(self.sees(self.conflicted, row), open_to_me)
                for action in (P.READ, P.UPDATE):
                    self.assertEqual(row.user_can(self.conflicted, action), open_to_me)


@enforced
class WallsAfterDeletionTests(SurvivorCase):
    def test_without_a_wall_people_keep_what_is_theirs(self):
        self.assert_mine(True)
        self.delete_the_matter()
        self.assert_mine(True)

    def test_a_screen_stays_up(self):
        barriers.screen("Acme", parties=[self.conflicted], objects=[self.matter])
        self.assert_mine(False)
        self.delete_the_matter()
        self.assert_mine(False)
        self.assertTrue(self.sees(self.colleague, self.document))

    def test_a_restricted_wall_stays_up(self):
        barriers.restrict(
            "Deal team", parties=[self.owner, self.colleague], objects=[self.matter]
        )
        self.delete_the_matter()
        self.assert_mine(False)
        for user in (self.owner, self.colleague):
            self.assertTrue(self.sees(user, self.document))
        # Lifting the wall opens what it was handed down to.
        Wall.objects.all().delete()
        self.assert_mine(True)

    def test_whichever_way_the_corpus_goes(self):
        """The admin site, or the account that owns it, for instance."""
        barriers.screen("Acme", parties=[self.conflicted], objects=[self.matter])
        Corpus.objects.filter(pk=self.matter.pk).delete()
        self.assert_mine(False)

    def test_a_thread_behind_the_wall_is_not_moderated_by_its_author(self):
        admin = User.objects.create_superuser(username="wall-admin", password="x")
        thread = self.mine["thread"]
        ModerationAction.objects.create(
            conversation=thread,
            action_type=ModerationActionType.LOCK_THREAD,
            moderator=self.owner,
            creator=self.owner,
        )
        barriers.screen("Acme", parties=[self.conflicted, admin], objects=[self.matter])
        self.delete_the_matter()
        thread.refresh_from_db()
        for user in (self.conflicted, admin):
            self.assertFalse(ConversationService.can_moderate(thread, user))
            visible = ModerationAction.objects.visible_to_user(user)
            self.assertFalse(visible.exists())

    def test_the_audit_trail_says_what_the_wall_was_handed_down_to(self):
        barriers.screen("Acme", parties=[self.conflicted], objects=[self.matter])
        AuditEvent.objects.all().delete()
        self.delete_the_matter()
        added = AuditEvent.objects.filter(action=AuditEvent.Action.OBJECT_PROTECTED)
        self.assertIn(str(self.document.pk), added.values_list("object_pk", flat=True))

    def test_a_wall_that_is_switched_off_is_handed_down_as_well(self):
        wall = barriers.screen(
            "Acme",
            parties=[self.conflicted],
            objects=[self.matter],
            is_active=False,
        )
        self.delete_the_matter()
        self.assert_mine(True)
        Wall.objects.filter(pk=wall.pk).update(is_active=True)
        self.assert_mine(False)

    def test_a_wall_that_is_limited_to_permissions_stays_up(self):
        """The permissions of a corpus mean nothing on what is left of it."""
        reading = ["corpuses.read_corpus", "documents.read_document"]
        changing = ["corpuses.update_corpus", "documents.update_document"]
        for wall, permissions in (("Screen", reading), ("Hold", changing)):
            with self.subTest(wall), transaction.atomic():
                barriers.screen(
                    wall,
                    parties=[self.conflicted],
                    objects=[self.matter],
                    permissions=permissions,
                )
                before = self.what_i_may()
                self.assertNotIn(P.UPDATE, before["note"])
                Corpus.objects.get(pk=self.matter.pk).delete()
                self.assertEqual(self.what_i_may(), before)
                transaction.set_rollback(True)

    def test_a_wall_takes_nothing_more_from_the_other_matters_behind_it(self):
        """What it has to name for one goes on a wall of its own."""
        other = Document.objects.create(title="Other", creator=self.owner)
        set_permissions_for_obj_to_user(self.conflicted, other, [P.READ])
        about_other = Conversation.objects.create(
            title="About it", chat_with_document=other, creator=self.conflicted
        )
        wall = barriers.screen(
            "Screen",
            parties=[self.conflicted],
            objects=[self.matter, other],
            permissions=["corpuses.read_corpus", "documents.update_document"],
            reference="M-1",
        )
        self.assertTrue(self.sees(self.conflicted, about_other))
        before = self.what_i_may()
        named = set(wall.permissions.values_list("codename", flat=True))
        self.delete_the_matter()
        self.assertEqual(self.what_i_may(), before)
        self.assertTrue(self.sees(self.conflicted, about_other))
        self.assertEqual(
            set(wall.permissions.values_list("codename", flat=True)), named
        )
        copy = Wall.objects.exclude(pk=wall.pk).get()
        self.assertEqual((copy.kind, copy.reference), (wall.kind, "M-1"))
        self.assertIn("Screen (corpus", copy.name)

    def test_the_memory_of_a_corpus_is_deleted_alone(self):
        """It belongs to the corpus without a path in it."""
        memory = Document.objects.create(title="Memory", creator=self.owner)
        Corpus.objects.filter(pk=self.matter.pk).update(memory_document=memory)
        chat = Conversation.objects.create(
            title="About it", chat_with_document=memory, creator=self.conflicted
        )
        barriers.screen("Acme", parties=[self.conflicted], objects=[self.matter])
        self.assertFalse(self.sees(self.conflicted, chat))
        memory.delete()
        self.assertFalse(self.sees(self.conflicted, chat))

    def what_i_may(self) -> dict[str, list[P]]:
        found = {}
        for name, row in self.mine.items():
            row = type(row).objects.get(pk=row.pk)
            found[name] = [
                action
                for action in (P.READ, P.UPDATE, P.DELETE)
                if row.user_can(self.conflicted, action)
            ]
            self.assertEqual(P.READ in found[name], self.sees(self.conflicted, row))
        return found

    def test_every_survivor_has_the_permissions_that_a_wall_can_name(self):
        """``hand_down`` names them on the wall. One that is missing would let through."""
        for label in wall_cover._ABOUT_A_MATTER:
            lookups = wall_cover.matters_of(label)
            model = apps.get_model(label)
            for name in {"corpus", "document"} & set(lookups):
                field = lookups[name]
                if (
                    "__" in field
                    or model._meta.get_field(field).remote_field.on_delete
                    is not SET_NULL
                ):
                    continue
                own = {
                    codename
                    for codename, _ in model._meta.permissions
                    for verb in ("read", "update", "remove")
                    if codename == f"{verb}_{model._meta.model_name}"
                }
                with self.subTest(label):
                    self.assertEqual(len(own), 3)

    def test_what_was_about_a_document_alone(self):
        """A deleted document takes its own wall along, and its corpus reaches it no more."""
        mine = {"creator": self.conflicted}
        chat = Conversation.objects.create(
            title="About it", chat_with_document=self.document, **mine
        )
        extract = Extract.objects.create(
            name="On it", fieldset=self.mine["extract"].fieldset, **mine
        )
        extract.documents.add(self.document)
        analysis = Analysis.objects.create(
            analyzer=self.mine["analysis"].analyzer, **mine
        )
        analysis.analyzed_documents.add(self.document)
        left = (chat, extract, analysis)

        def seen():
            return [self.sees(self.conflicted, row) for row in left]

        reading = ["documents.read_document"]
        for number, (behind, permissions, expected) in enumerate(
            (
                (self.document, [], [False] * 3),
                (self.matter, [], [False] * 3),
                # A run is closed by a wall that takes everything, or names runs.
                (self.document, reading, [False, True, True]),
                (self.matter, reading, [False, True, True]),
            )
        ):
            with self.subTest(behind=behind, permissions=permissions):
                with transaction.atomic():
                    barriers.screen(
                        f"Acme {number}",
                        parties=[self.conflicted],
                        objects=[behind],
                        permissions=permissions,
                    )
                    self.assertEqual(seen(), expected)
                    self.delete_the_document()
                    self.assertEqual(seen(), expected)
                    transaction.set_rollback(True)
        self.delete_the_document()
        self.assertEqual(seen(), [True] * 3)

    def delete_the_document(self) -> None:
        document = Document.objects.get(pk=self.document.pk)
        trash = DocumentLifecycleService
        for step in (trash.soft_delete_document, trash.permanently_delete_document):
            done, error = step(user=self.owner, document=document, corpus=self.matter)
            self.assertTrue(done, error)
        self.assertFalse(Document.objects.filter(pk=document.pk).exists())

    def test_what_was_about_a_document_that_was_filed_nowhere(self):
        loose = Document.objects.create(title="Loose", creator=self.owner)
        set_permissions_for_obj_to_user(self.conflicted, loose, [P.READ])
        chat = Conversation.objects.create(
            title="About it", chat_with_document=loose, creator=self.conflicted
        )
        barriers.screen("Memo", parties=[self.conflicted], objects=[loose])
        self.assertFalse(self.sees(self.conflicted, chat))
        loose.delete()
        self.assertFalse(self.sees(self.conflicted, chat))

    def test_the_memory_of_a_corpus_is_behind_its_wall(self):
        """It is a document that is filed nowhere, and belongs to the owner."""
        memory = _get_or_create_document(self.matter, self.owner)
        self.assertTrue(self.sees(self.owner, memory))
        barriers.restrict("Team", parties=[self.colleague], objects=[self.matter])
        self.assertFalse(self.sees(self.owner, memory))
        self.assertFalse(memory.user_can(self.owner, P.READ))
        Corpus.objects.get(pk=self.matter.pk).delete()
        self.assertFalse(self.sees(self.owner, memory))


@enforced
class WallsAroundVersionsTests(EthicalWallCase):
    """A wall around one document also goes around what replaces it."""

    def replace(self, content: bytes) -> Document:
        path = DocumentPath.objects.live(document=self.document).get().path
        document, status, _ = import_document(
            corpus=self.matter, path=path, content=content, user=self.owner
        )
        self.assertEqual(status, "updated")
        return document

    def test_a_new_version_is_behind_the_wall(self):
        set_permissions_for_obj_to_user(self.conflicted, self.matter, [P.READ])
        barriers.screen("Memo", parties=[self.conflicted], objects=[self.document])
        version = self.replace(b"Second draft")
        self.assertTrue(self.sees(self.colleague, version))
        self.assertFalse(self.sees(self.conflicted, version))
        self.assertFalse(version.user_can(self.conflicted, P.READ))
        listed = CorpusDocumentService.get_corpus_documents(
            self.conflicted, self.matter
        )
        self.assertNotIn(version, listed)

    def test_a_new_version_has_to_be_kept_like_the_one_before(self):
        """A hold that leaves READ goes along too."""
        barriers.hold("Case", [self.document], ["documents.remove_document"])
        version = self.replace(b"Second draft")
        self.assertTrue(version.user_can(self.owner, P.READ))
        self.assertFalse(version.user_can(self.owner, P.DELETE))

    def test_a_restored_version_brings_its_wall_back(self):
        """Its content is that of the walled version, whatever came in between."""
        set_permissions_for_obj_to_user(self.conflicted, self.matter, [P.READ])
        self.replace(b"Second draft")
        barriers.screen("Memo", parties=[self.conflicted], objects=[self.document])
        result = DocumentVersionService.restore_to_version(
            self.owner, self.document.pk, self.matter.pk
        )
        self.assertTrue(result.ok, result.error)
        restored = DocumentPath.objects.live(corpus=self.matter).get().document
        self.assertFalse(self.sees(self.conflicted, restored))
        self.assertTrue(self.sees(self.colleague, restored))


class WallsAreKeptWhileTheyAreOffTests(SurvivorCase):
    def test_a_wall_is_handed_down_before_enforcement_starts(self):
        """Walls are stored either way, and somebody may switch them on later."""
        barriers.screen("Acme", parties=[self.conflicted], objects=[self.matter])
        self.delete_the_matter()
        self.assert_mine(True)
        with enforced:
            self.assert_mine(False)


@enforced
class HeldNoteTests(EthicalWallCase):
    """A legal hold leaves READ. Authorship used to override the rest of it."""

    note: ClassVar[Note]

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        cls.note = Note.objects.create(
            title="My note",
            content="First",
            document=cls.document,
            corpus=cls.matter,
            creator=cls.owner,
        )

    CHANGE = """
        mutation ($note: ID!) {
            updateNote(noteId: $note, newContent: "Second") { ok }
        }
    """
    DELETE = "mutation ($note: String!) { deleteNote(id: $note) { ok } }"

    def attempt(self, query) -> bool:
        note = to_global_id("NoteType", self.note.pk)
        try:
            (result,) = execute_as(self.owner, query, note=note).values()
        except AssertionError:  # ``deleteNote`` raises its refusals.
            return False
        return result["ok"]

    def test_the_author_reads_a_held_note_and_changes_nothing(self):
        on_document = ["documents.update_document", "documents.remove_document"]
        on_corpus = ["corpuses.update_corpus", "corpuses.remove_corpus"]
        on_notes = ["annotations.update_note", "annotations.remove_note"]
        for held, permissions in (
            (self.document, on_document),
            (self.document, on_notes),
            (self.matter, on_corpus),
            (self.matter, on_notes),
        ):
            hold = barriers.hold("Hold", objects=[held], permissions=permissions)
            with self.subTest(held=held._meta.model_name, permissions=permissions):
                for user in (self.owner, self.colleague):
                    self.assertTrue(self.sees(user, self.note))
                    self.assertTrue(self.note.user_can(user, P.READ))
                    self.assertFalse(self.note.user_can(user, P.UPDATE))
                    self.assertFalse(self.note.user_can(user, P.DELETE))
                    self.assertEqual(
                        BaseService.rights([self.note], user)[self.note.pk]
                        & {P.READ, P.UPDATE, P.DELETE},
                        {P.READ},
                    )
                self.assertFalse(self.attempt(self.CHANGE))
                self.assertFalse(self.attempt(self.DELETE))
                self.note.refresh_from_db()
                self.assertEqual(self.note.content, "First")
            hold.delete()

        self.assertTrue(self.attempt(self.CHANGE))
        self.assertTrue(self.attempt(self.DELETE))
        self.assertFalse(Note.objects.filter(pk=self.note.pk).exists())

    def test_a_hold_on_one_change_allows_the_other(self):
        barriers.hold(
            "Hold", objects=[self.document], permissions=["documents.remove_document"]
        )
        self.assertTrue(self.attempt(self.CHANGE))
        self.assertFalse(self.attempt(self.DELETE))

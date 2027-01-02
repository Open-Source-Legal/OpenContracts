"""What has to stay as it is stays, whichever rule lets somebody at it otherwise.

``test_mutations_follow_checks.py`` has the mutations that change one row. These are the
others: what a service writes besides, or for a reason of its own.
"""

from io import BytesIO
from typing import Any, ClassVar
from unittest.mock import patch
from zipfile import ZipFile

from asgiref.sync import async_to_sync
from django.core.files.base import ContentFile
from django.db import transaction
from django.test import override_settings
from walls import barriers
from walls.models import AuditEvent

from opencontractserver.agents.memory import get_memory_for_injection, read_memory
from opencontractserver.agents.services import CorpusMemoryService
from opencontractserver.badges.models import Badge, UserBadge
from opencontractserver.constants.permissioning import WRITE_REFUSED
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
    CorpusModerator,
    ModerationAction,
)
from opencontractserver.conversations.services import ConversationService
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusFolder,
    TemporaryFileHandle,
)
from opencontractserver.corpuses.services import WorkspaceService
from opencontractserver.document_imports.services import import_document_for_user
from opencontractserver.documents.models import Document
from opencontractserver.enrichment.authorities import (
    AuthorityCorpusBootstrapper,
    AuthoritySection,
)
from opencontractserver.extracts.models import Column, Datacell, Fieldset
from opencontractserver.extracts.services import MetadataService
from opencontractserver.tasks.import_tasks import process_documents_zip
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.permissioning.test_private_names import NamesTestCase
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.export_v2 import package_metadata_schema
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)

enforced = override_settings(WALLS_ENFORCE_WALLS=True)


@enforced
class DiscussionTests(NamesTestCase):
    moderator: ClassVar[User]
    root: ClassVar[User]
    thread: ClassVar[Conversation]
    message: ClassVar[ChatMessage]
    everyone: ClassVar[tuple[User, ...]]

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.moderator = User.objects.create_user("moderator")
        cls.root = User.objects.create_superuser("root", password="x")
        for user in (cls.colleague, cls.moderator, cls.root):
            grant(user, cls.corpus, [P.READ])
        CorpusModerator.objects.create(
            corpus=cls.corpus,
            user=cls.moderator,
            permissions=["lock_threads", "delete_threads", "delete_messages"],
            creator=cls.owner,
        )
        cls.thread = Conversation.objects.create(
            title="Defect",
            chat_with_corpus=cls.corpus,
            conversation_type=ConversationTypeChoices.THREAD,
            creator=cls.colleague,
        )
        cls.message = ChatMessage.objects.create(
            conversation=cls.thread,
            msg_type="HUMAN",
            content="We knew",
            creator=cls.colleague,
        )
        cls.everyone = (cls.owner, cls.colleague, cls.moderator, cls.root)

    def hold(self, around, *names):
        permissions = [f"conversations.{name}" for name in names]
        return barriers.hold(f"Hold on {around}", [around], permissions)

    def test_the_text_of_a_message(self):
        """The hold can be around the message, its thread, or the corpus."""
        for around in (self.message, self.thread, self.corpus):
            with self.subTest(around=around):
                self.assertTrue(
                    ConversationService.can_edit_message(self.colleague, self.message)
                )
                wall = self.hold(around, "update_chatmessage")
                for user in self.everyone:
                    result = ConversationService.edit_message(
                        user, self.message.pk, "We did not know"
                    )
                    self.assertFalse(result.ok, user)
                self.message.refresh_from_db()
                self.assertEqual(self.message.content, "We knew")
                wall.delete()
        self.assertTrue(
            ConversationService.edit_message(
                self.colleague, self.message.pk, "We knew in May"
            ).ok
        )

    def test_a_message_is_not_removed(self):
        wall = self.hold(self.thread, "remove_chatmessage")
        for user in self.everyone:
            self.assertFalse(ConversationService.can_remove(user, self.message), user)
            self.assertFalse(
                ConversationService.delete(user, ChatMessage, self.message.pk).ok
            )
            with self.assertRaises(PermissionError):
                self.message.soft_delete_message(user)
        # It says nothing about the thread or the text.
        self.assertTrue(
            ConversationService.can_edit_message(self.colleague, self.message)
        )
        self.assertTrue(
            ConversationService.can_moderate(self.thread, self.moderator, "lock")
        )
        wall.delete()
        self.assertTrue(
            ConversationService.delete(self.moderator, ChatMessage, self.message.pk).ok
        )

    def test_a_thread_is_not_moderated(self):
        changes = ("lock", "unlock", "restore_thread")
        for names, stopped, open_ones in (
            (["update_conversation"], changes, ("soft_delete_thread",)),
            (["remove_conversation"], ("soft_delete_thread",), changes),
        ):
            wall = self.hold(self.corpus, *names)
            for user in self.everyone:
                with self.subTest(hold=names, user=user):
                    self.assertTrue(ConversationService.can_moderate(self.thread, user))
                    for action in stopped:
                        self.assertFalse(
                            ConversationService.can_moderate(self.thread, user, action)
                        )
                    for action in open_ones:
                        self.assertTrue(
                            ConversationService.can_moderate(self.thread, user, action)
                        )
            wall.delete()

    def test_an_action_is_not_rolled_back(self):
        """A restored thread has changed as well."""
        self.assertTrue(
            ConversationService.moderate(
                self.moderator, self.thread.pk, "soft_delete_thread"
            ).ok
        )
        action = ModerationAction.objects.get()
        wall = self.hold(self.corpus, "update_conversation")
        self.assertFalse(ConversationService.roll_back(self.moderator, action.pk).ok)
        self.assertFalse(
            ConversationService.moderate(
                self.moderator, self.thread.pk, "restore_thread"
            ).ok
        )
        wall.delete()
        self.assertTrue(ConversationService.roll_back(self.moderator, action.pk).ok)


@enforced
class CorpusRecordTests(NamesTestCase):
    def test_shared_memory_follows_its_document(self):
        memory = Document.objects.create(
            title="Memory",
            creator=self.owner,
            txt_extract_file=ContentFile(b"Ask for the annex.", name="memory.md"),
        )
        self.corpus.memory_document = memory
        self.corpus.save(update_fields=["memory_document"])
        grant(self.colleague, self.corpus, [P.CRUD])

        def read(user):
            return CorpusMemoryService.get_memory(user, self.corpus.pk, personal=False)

        def edit(user):
            shown = read(user)
            return CorpusMemoryService.edit_memory(
                user,
                self.corpus.pk,
                personal=False,
                content="Forget the annex.",
                base_version=shown.version if shown else "",
            ).ok

        wall = barriers.hold("Kept", [memory], ["documents.update_document"])
        for user in (self.owner, self.colleague):
            self.assertEqual(read(user).content, "Ask for the annex.")
            self.assertFalse(read(user).can_edit)
            self.assertFalse(edit(user))
        wall.delete()

        wall = barriers.screen("Not theirs", [self.colleague], [memory])
        self.assertIsNone(read(self.colleague))
        self.assertFalse(
            CorpusMemoryService.can_read_shared(self.colleague.pk, self.corpus)
        )
        self.assertFalse(edit(self.colleague))
        self.assertTrue(CorpusMemoryService.can_read_shared(self.owner, self.corpus))
        # Nor does an agent get it, that works for them.
        for user, text in ((self.colleague, ""), (self.owner, "Ask for the annex.")):
            # It would close the connection that the test runs on.
            with patch("channels.db.close_old_connections"):
                given = async_to_sync(get_memory_for_injection)(
                    self.corpus, reader_id=user.pk
                )
            self.assertEqual(given, text)
        # Personal memory is about nobody else.
        data = execute_as(
            self.colleague,
            """query ($id: ID!) { corpusMemory(corpusId: $id) {
                enabled shared { content } personal { canEdit }
            } }""",
            id=self.gid(self.corpus),
        )
        self.assertIsNone(data["corpusMemory"]["shared"])
        self.assertTrue(data["corpusMemory"]["personal"]["canEdit"])
        wall.delete()
        self.assertTrue(edit(self.colleague))
        self.corpus.refresh_from_db()
        self.assertIn("Forget the annex.", read_memory(self.corpus))

    def folder_tree(self) -> dict[str, CorpusFolder]:
        """outer / kept / inner"""
        folders, parent = {}, None
        for name in ("outer", "kept", "inner"):
            parent = folders[name] = CorpusFolder.objects.create(
                name=name, corpus=self.corpus, parent=parent, creator=self.owner
            )
        return folders

    def change(self, call) -> bool:
        data = execute_as(self.owner, f"mutation {{ {call} {{ ok message }} }}")
        return data[call.partition("(")[0]]["ok"]

    def test_a_folder_does_not_go_along_with_others(self):
        folders = self.folder_tree()
        outer = self.gid(folders["outer"])
        delete = 'deleteCorpusFolder(folderId: "%s", deleteContents: %s)'
        for action, calls in (
            (
                "remove_corpusfolder",
                (
                    delete % (outer, "true"),
                    f'emptyCorpus(corpusId: "{self.gid(self.corpus)}")',
                ),
            ),
            # Without its contents, the folders in it move up.
            ("update_corpusfolder", (delete % (outer, "false"),)),
        ):
            for call in calls:
                with self.subTest(call=call):
                    wall = barriers.hold(
                        "Kept", [folders["kept"]], [f"corpuses.{action}"]
                    )
                    before = list(
                        CorpusFolder.objects.without_tree_fields()
                        .order_by("pk")
                        .values_list("pk", "parent_id")
                    )
                    self.assertFalse(self.change(call))
                    self.assertEqual(
                        list(
                            CorpusFolder.objects.without_tree_fields()
                            .order_by("pk")
                            .values_list("pk", "parent_id")
                        ),
                        before,
                    )
                    wall.delete()
                    with transaction.atomic():
                        self.assertTrue(self.change(call))
                        transaction.set_rollback(True)

    def test_a_folder_that_is_hidden_is_as_good_as_missing(self):
        """Also as a place to put something."""
        folders = self.folder_tree()
        hidden = folders["kept"]
        gone = CorpusFolder.objects.create(
            name="Gone", corpus=self.corpus, creator=self.owner
        )
        missing = self.gid(gone)
        gone.delete()
        corpus, document = self.gid(self.corpus), self.gid(self.document)
        calls = (
            'updateCorpusFolder(folderId: "%s", name: "New")',
            f'createCorpusFolder(corpusId: "{corpus}", name: "New", parentId: "%s")',
            f'moveDocumentToFolder(documentId: "{document}", corpusId: "{corpus}", '
            'folderId: "%s")',
        )
        barriers.screen("Not theirs", [self.owner], [hidden])
        for call in calls:
            name = call.partition("(")[0]
            with self.subTest(name):
                answers = [
                    execute_as(
                        self.owner, f"mutation {{ {call % folder} {{ ok message }} }}"
                    )[name]
                    for folder in (self.gid(hidden), missing)
                ]
                self.assertFalse(answers[0]["ok"])
                self.assertEqual(answers[0], answers[1])
        uploaded = import_document_for_user(
            user=self.owner,
            file_bytes=b"Some text.",
            filename="note.txt",
            title="Note",
            description="",
            add_to_corpus_id=corpus,
            add_to_folder_id=self.gid(hidden),
        )
        self.assertIsNone(uploaded.document)

    def test_a_row_that_is_hidden_does_not_show_in_a_field_of_another(self):
        """A metadata value, a column of a schema and the badge of an award."""
        schema = Fieldset.objects.create(
            name="Fields", corpus=self.corpus, creator=self.owner
        )
        columns = [
            Column.objects.create(
                fieldset=schema,
                name=name,
                data_type="STRING",
                output_type="str",
                is_manual_entry=True,
                creator=self.owner,
            )
            for name in ("Rent", "Term")
        ]
        cells = [
            Datacell.objects.create(
                document=self.document,
                column=column,
                data={"value": column.name},
                data_definition="str",
                creator=self.owner,
            )
            for column in columns
        ]
        badges = [
            Badge.objects.create(
                name=name, description="x", icon="Star", creator=self.owner
            )
            for name in ("Reader", "Writer")
        ]
        for badge in badges:
            UserBadge.objects.create(user=self.owner, badge=badge)
        ids = {
            "document": self.gid(self.document),
            "corpus": self.gid(self.corpus),
            "schema": self.gid(schema),
        }

        def shown() -> dict[str, Any]:
            data = execute_as(
                self.owner,
                """query ($document: ID!, $corpus: ID!, $schema: ID!) {
                    documentMetadataDatacells(
                        documentId: $document, corpusId: $corpus
                    ) { data }
                    documentsMetadataDatacellsBatch(
                        documentIds: [$document], corpusId: $corpus
                    ) { datacells { data } }
                    fieldset(id: $schema) { fullColumnList { name } columnCount }
                    userBadges { edges { node { badge { name } } } }
                }""",
                **ids,
            )
            (batch,) = data["documentsMetadataDatacellsBatch"]
            return {
                "values": [
                    each["data"]["value"] for each in data["documentMetadataDatacells"]
                ],
                "values at once": [
                    each["data"]["value"] for each in batch["datacells"]
                ],
                "columns": [
                    each["name"] for each in data["fieldset"]["fullColumnList"]
                ],
                "count": data["fieldset"]["columnCount"],
                "awards": sorted(
                    edge["node"]["badge"]["name"]
                    for edge in data["userBadges"]["edges"]
                ),
            }

        self.assertEqual(
            {name: len(found) for name, found in shown().items() if name != "count"},
            {"values": 2, "values at once": 2, "columns": 2, "awards": 2},
        )
        wall = barriers.screen("Not theirs", [self.owner], [cells[0], badges[0]])
        found = shown()
        self.assertEqual(found["values"], ["Term"])
        self.assertEqual(found["values at once"], ["Term"])
        self.assertEqual(found["awards"], ["Writer"])
        barriers.screen("Nor this", [self.owner], [columns[0]])
        found = shown()
        self.assertEqual((found["columns"], found["count"]), (["Term"], 1))
        # Its values go along with it, without a wall of their own.
        wall.delete()
        found = shown()
        self.assertEqual(found["values"], ["Term"])
        self.assertEqual(found["values at once"], ["Term"])
        self.assertFalse(cells[0].user_can(self.owner, P.READ))
        self.assertTrue(cells[1].user_can(self.owner, P.READ))
        package = package_metadata_schema(self.corpus, user=self.owner)
        assert package is not None
        self.assertEqual([each["name"] for each in package["columns"]], ["Term"])
        self.assertEqual(
            [each["data"] for each in package["datacells"]], [{"value": "Term"}]
        )
        done = MetadataService.get_metadata_completion_status(
            self.owner, self.document.pk, self.corpus.pk
        )
        assert done is not None
        self.assertEqual((done["total_fields"], done["filled_fields"]), (1, 1))
        # As a field of the corpus it is as good as missing.
        fields = execute_as(
            self.owner,
            """query ($corpus: ID!) {
                corpusMetadataColumns(corpusId: $corpus) { name }
            }""",
            corpus=ids["corpus"],
        )["corpusMetadataColumns"]
        self.assertEqual([field["name"] for field in fields], ["Term"])
        gone = Column.objects.create(
            name="Gone", fieldset=schema, output_type="str", creator=self.owner
        )
        missing = self.gid(gone)
        gone.delete()
        place = f'documentId: "{ids["document"]}", corpusId: "{ids["corpus"]}"'
        for call in (
            'setMetadataValue(%s, columnId: "%s", value: "New")',
            'deleteMetadataValue(%s, columnId: "%s")',
        ):
            name = call.partition("(")[0]
            hidden, absent = (
                execute_as(
                    self.owner,
                    f"mutation {{ {call % (place, column)} {{ ok message }} }}",
                )[name]
                for column in (self.gid(columns[0]), missing)
            )
            self.assertEqual(hidden, absent)
            self.assertFalse(hidden["ok"])
        self.assertTrue(Datacell.objects.filter(data={"value": "Rent"}).exists())

    def test_an_entry_names_what_was_in_the_way(self):
        """The value, or the document."""
        schema = Fieldset.objects.create(
            name="Fields", corpus=self.corpus, creator=self.owner
        )
        column = Column.objects.create(
            fieldset=schema, name="Rent", output_type="str", creator=self.owner
        )
        cell = Datacell.objects.create(
            document=self.document,
            column=column,
            data={"value": "x"},
            data_definition="str",
            creator=self.owner,
        )
        for row, permission in (
            (cell, "extracts.update_datacell"),
            (self.document, "documents.update_document"),
        ):
            with self.subTest(permission):
                wall = barriers.hold(permission, [row], [permission])
                allowed, _ = MetadataService.check_metadata_mutation_permission(
                    self.owner, self.document.pk, self.corpus.pk, "UPDATE", column.pk
                )
                self.assertFalse(allowed)
                entry = AuditEvent.objects.filter(action=WRITE_REFUSED).latest("pk")
                self.assertEqual(
                    (entry.object_pk, entry.permission),
                    (str(row.pk), permission.partition(".")[2]),
                )
                wall.delete()

    def test_a_metadata_value(self):
        """The hold can be around the document, and name the values."""
        schema = Fieldset.objects.create(
            name="Fields", corpus=self.corpus, creator=self.owner
        )
        column = Column.objects.create(
            fieldset=schema,
            name="Rent",
            data_type="STRING",
            output_type="str",
            is_manual_entry=True,
            creator=self.owner,
        )
        ids = {
            "document": self.gid(self.document),
            "corpus": self.gid(self.corpus),
            "column": self.gid(column),
        }
        place = "documentId: $document, corpusId: $corpus, columnId: $column"

        def run(name, extra=""):
            data = execute_as(
                self.owner,
                f"""mutation ($document: ID!, $corpus: ID!, $column: ID!) {{
                    {name}({place}{extra}) {{ ok }}
                }}""",
                **ids,
            )
            return data[name]["ok"]

        def value():
            cells = MetadataService.values(document=self.document, column=column)
            return cells.values_list("data", flat=True).first()

        self.assertTrue(run("setMetadataValue", ', value: "100"'))
        for around in (self.document, Datacell.objects.get(column=column)):
            with self.subTest(around=around):
                wall = barriers.hold(
                    "Kept",
                    [around],
                    ["extracts.update_datacell", "extracts.remove_datacell"],
                )
                cell = Datacell.objects.get(column=column)
                self.assertFalse(cell.user_can(self.owner, P.UPDATE))
                self.assertFalse(run("setMetadataValue", ', value: "200"'))
                self.assertFalse(run("deleteMetadataValue"))
                self.assertEqual(value(), {"value": "100"})
                wall.delete()
        self.assertTrue(run("setMetadataValue", ', value: "200"'))
        self.assertTrue(run("deleteMetadataValue"))

    def test_deleting_a_badge_deletes_its_awards(self):
        badge = Badge.objects.create(
            name="Closer",
            description="x",
            icon="Trophy",
            badge_type="CORPUS",
            corpus=self.corpus,
            creator=self.owner,
        )
        UserBadge.objects.create(user=self.colleague, badge=badge, corpus=self.corpus)

        def delete():
            data = execute_as(
                self.owner,
                "mutation ($id: ID!) { deleteBadge(badgeId: $id) { ok } }",
                id=self.gid(badge),
            )
            return data["deleteBadge"]["ok"]

        wall = barriers.hold("Kept", [self.corpus], ["corpuses.remove_corpus"])
        self.assertFalse(delete())
        self.assertTrue(UserBadge.objects.exists())
        wall.delete()
        self.assertTrue(delete())


@enforced
class OwnCorpusTests(NamesTestCase):
    """What names no corpus goes to a corpus of one's own, by the same rule."""

    def setUp(self):
        self.mine = Corpus.get_or_create_personal_corpus(self.owner)

    def documents(self, corpus=None):
        return (corpus or self.mine)._get_active_documents().count()

    def hold(self, corpus=None):
        return barriers.hold("Kept", [corpus or self.mine], ["corpuses.update_corpus"])

    def upload(self):
        return import_document_for_user(
            user=self.owner,
            file_bytes=b"Some text.",
            filename="note.txt",
            title="Note",
            description="",
        )

    def test_an_upload(self):
        wall = self.hold()
        self.assertIsNone(self.upload().document)
        self.assertEqual(self.documents(), 0)
        wall.delete()
        self.assertIsNotNone(self.upload().document)

    def test_what_the_app_saves_to_the_workspace(self):
        def save():
            return WorkspaceService.save_markdown(
                user=self.owner, title="Answer", content="x", folder_name="Saved"
            )

        wall = self.hold()
        with self.assertRaises(Corpus.DoesNotExist), transaction.atomic():
            save()
        self.assertFalse(CorpusFolder.objects.filter(corpus=self.mine).exists())
        wall.delete()
        self.assertIsNotNone(save())

    def test_an_archive(self):
        def run():
            archive = BytesIO()
            with ZipFile(archive, "w") as files:
                files.writestr("note.txt", "Some text.")
            handle = TemporaryFileHandle.objects.create()
            handle.file.save("notes.zip", ContentFile(archive.getvalue()))
            return process_documents_zip(handle.pk, self.owner.pk, "job")

        wall = self.hold()
        refused = run()
        self.assertFalse(refused["success"])
        self.assertIn("personal corpus", refused["errors"][0])
        self.assertEqual(self.documents(), 0)
        wall.delete()
        self.assertEqual(run()["processed_files"], 1)

    def test_a_corpus_of_authorities(self):
        """It is found by its title or slug among those of the person."""
        title = "Leasing Act"

        def install(text):
            return AuthorityCorpusBootstrapper().bootstrap(
                creator_id=self.owner.pk,
                corpus_title=title,
                sections=[AuthoritySection(key="la:1", heading="Section 1", text=text)],
            )

        install("Old text")
        corpus = Corpus.objects.get(title=title)
        wall = self.hold(corpus)
        with self.assertRaises(Corpus.DoesNotExist), transaction.atomic():
            install("New text")
        (section,) = corpus._get_active_documents()
        self.assertEqual(section.txt_extract_file.read(), b"Old text")
        wall.delete()
        install("New text")
        (section,) = corpus._get_active_documents()
        self.assertEqual(section.txt_extract_file.read(), b"New text")

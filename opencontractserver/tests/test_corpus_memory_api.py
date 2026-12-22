"""People reading, editing and auditing corpus memories.

The deal room, its people and the stand-in curation model come from
``test_per_user_corpus_memory``. Olivia owns the room, Alice and Bob may read
it. Everything here goes through the GraphQL API the Memory tab uses, and is
checked against what an agent would then be given.
"""

import json
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync, sync_to_async
from django.apps import apps
from django.contrib import admin
from django.contrib.auth.models import AnonymousUser
from django.db import connection

from config.graphql.schema import schema
from config.graphql.testing import Client
from opencontractserver.agents.memory import (
    diff_memory,
    get_memory_for_injection,
    write_memory,
)
from opencontractserver.agents.models import CorpusMemoryRevision, CorpusUserMemory
from opencontractserver.constants.agent_memory import (
    MEMORY_HISTORY_LIMIT,
    MEMORY_INSIGHT_MAX_LENGTH,
    MEMORY_MAX_LENGTH,
    PERSONAL_MEMORY_MAX_INSIGHTS_PER_SECTION,
)
from opencontractserver.constants.document_processing import MARKDOWN_MIME_TYPE
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import CorpusService
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.mcp.tools import get_corpus_info, list_documents
from opencontractserver.tasks.memory_tasks import _curate_corpus_memory_async
from opencontractserver.tests.test_per_user_corpus_memory import (
    ALICES_SECRET,
    OLIVIAS_TIP,
    DealRoomMemory,
)
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.users.models import User
from opencontractserver.utils.corpus_collector import collect_corpus_objects
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

MEMORY = """
query ($corpusId: ID!) {
  corpusMemory(corpusId: $corpusId) {
    enabled
    shared { content version canEdit }
    personal { content version canEdit }
  }
}
"""
HISTORY = """
query ($corpusId: ID!, $personal: Boolean!) {
  corpusMemoryHistory(corpusId: $corpusId, personal: $personal) {
    id byAgent created diff author { slug }
  }
}
"""
UPDATE = """
mutation ($corpusId: ID!, $personal: Boolean!, $content: String!, $baseVersion: String!) {
  updateCorpusMemory(
    corpusId: $corpusId, personal: $personal, content: $content, baseVersion: $baseVersion
  ) { ok message }
}
"""
# What the corpus's Documents tab and home page ask for.
CORPUS_DOCUMENTS = """
query ($corpusId: String!) {
  documents(inCorpusWithId: $corpusId, includeCaml: true) { edges { node { title } } }
  documentStats(inCorpusWithId: $corpusId, includeCaml: true) { totalDocs }
}
"""
# The document library and the @-mention picker, across every corpus.
ALL_DOCUMENTS = """
query {
  documents { edges { node { title } } }
  documentStats { totalDocs }
  searchDocumentsForMention { edges { node { title } } }
}
"""
NOTES = "Negotiation Notes"
VISITOR = AnonymousUser()
NOT_EDITABLE = "Memory not found or you do not have permission to edit it."


class MemoryTab(DealRoomMemory):
    """What a person can do from the Memory tab."""

    def run_as(self, user, query, corpus=None, **variables):
        # A fresh request each time, as in the app: permission answers are
        # cached per request.
        return Client(schema).execute(
            query,
            variables={
                "corpusId": to_global_id("CorpusType", (corpus or self.room).pk),
                **variables,
            },
            context_value=SimpleNamespace(user=user, META={}, method="POST"),
        )

    def see(self, user, corpus=None):
        result = self.run_as(user, MEMORY, corpus)
        self.assertNotIn("errors", result)
        return result["data"]["corpusMemory"]

    def history(self, user, *, personal):
        result = self.run_as(user, HISTORY, personal=personal)
        self.assertNotIn("errors", result)
        return result["data"]["corpusMemoryHistory"]

    def edit(self, user, content, *, personal, version=None):
        """Open the tab, change the text and save it."""
        if version is None:
            memory = self.see(user)["personal" if personal else "shared"]
            version = memory["version"]
        result = self.run_as(
            user, UPDATE, personal=personal, content=content, baseVersion=version
        )
        self.assertNotIn("errors", result)
        return result["data"]["updateCorpusMemory"]

    def given_to_agent(self, user=None):
        """The memory text an agent's prompt would receive."""
        return async_to_sync(get_memory_for_injection)(
            Corpus.objects.get(pk=self.room.pk), owner_id=user and user.pk
        )


class WhoSeesWhat(MemoryTab):
    def setUp(self):
        super().setUp()
        self.share(self.olivia, OLIVIAS_TIP)
        self.distil(self.chat(self.alice), insights=[ALICES_SECRET])

    def test_a_reader_sees_shared_memory_and_only_their_own_notes(self):
        alice, bob = self.see(self.alice), self.see(self.bob)

        self.assertIn(ALICES_SECRET, alice["personal"]["content"])
        self.assertIn(OLIVIAS_TIP, alice["shared"]["content"])
        self.assertIn(OLIVIAS_TIP, bob["shared"]["content"])
        self.assertNotIn(ALICES_SECRET, json.dumps(bob))
        self.assertEqual(bob["personal"]["content"], "")

    def test_a_reader_may_edit_only_their_own_notes(self):
        memory = self.see(self.alice)
        self.assertTrue(memory["personal"]["canEdit"])
        self.assertFalse(memory["shared"]["canEdit"])
        self.assertTrue(self.see(self.olivia)["shared"]["canEdit"])

    def test_neither_the_owner_nor_a_superuser_sees_someone_elses_notes(self):
        root = User.objects.create_superuser(username="root")
        for user in (self.olivia, root):
            with self.subTest(user=user.username):
                self.assertNotIn(ALICES_SECRET, json.dumps(self.see(user)))
                self.assertEqual(self.history(user, personal=True), [])
                self.assertNotIn(
                    ALICES_SECRET, json.dumps(self.history(user, personal=False))
                )

    def test_a_private_corpus_looks_the_same_as_a_missing_one(self):
        stranger = User.objects.create_user(username="stranger")
        missing = SimpleNamespace(pk=self.room.pk + 1000)
        for user in (stranger, VISITOR):
            with self.subTest(user=str(user)):
                self.assertIsNone(self.see(user))
                self.assertIsNone(self.see(user, corpus=missing))
                self.assertEqual(self.history(user, personal=False), [])

    def test_a_visitor_to_a_public_corpus_sees_only_shared_memory(self):
        Corpus.objects.filter(pk=self.room.pk).update(is_public=True)
        memory = self.see(VISITOR)

        self.assertIn(OLIVIAS_TIP, memory["shared"]["content"])
        self.assertFalse(memory["shared"]["canEdit"])
        self.assertIsNone(memory["personal"])

    def test_losing_the_corpus_closes_both_memories(self):
        set_permissions_for_obj_to_user(self.alice, self.room, [])
        self.assertIsNone(self.see(self.alice))
        self.assertEqual(self.history(self.alice, personal=True), [])
        self.assertEqual(
            self.edit(self.alice, "still here", personal=True, version="any"),
            {"ok": False, "message": NOT_EDITABLE},
        )

    def test_the_documents_bookkeeping_is_not_shown(self):
        self.assertNotIn("curation_count", self.see(self.olivia)["shared"]["content"])

    def test_a_memory_that_was_only_set_up_reads_as_empty(self):
        other = Corpus.objects.create(title="New room", creator=self.olivia)
        write_memory(other, lambda current: current, self.olivia)
        self.assertEqual(self.see(self.olivia, other)["shared"]["content"], "")
        self.assertFalse(self.see(self.olivia, other)["enabled"])

    def test_a_section_with_nothing_in_it_is_not_shown(self):
        self.assertEqual(
            self.see(self.olivia)["shared"]["content"],
            f"## Collection Patterns\n\n{OLIVIAS_TIP}",
        )


class EditingAMemory(MemoryTab):
    def test_an_edit_to_personal_notes_reaches_only_that_users_agent(self):
        self.distil(self.chat(self.alice), insights=[ALICES_SECRET])
        self.distil(self.chat(self.bob), insights=[OLIVIAS_TIP])

        self.assertTrue(self.edit(self.alice, "- I prefer tables", personal=True)["ok"])

        self.assertEqual(self.given_to_agent(self.alice), "- I prefer tables")
        self.assertIn(OLIVIAS_TIP, self.given_to_agent(self.bob))
        self.assertEqual(self.given_to_agent(), "")

    def test_clearing_personal_notes_leaves_the_agent_nothing(self):
        self.distil(self.chat(self.alice), insights=[ALICES_SECRET])
        self.assertTrue(self.edit(self.alice, "", personal=True)["ok"])
        self.assertEqual(self.given_to_agent(self.alice), "")

    def test_notes_can_be_written_before_any_chat_and_curation_adds_to_them(self):
        self.edit(self.alice, "I work on leases.", personal=True)
        self.distil(self.chat(self.alice), insights=[OLIVIAS_TIP])

        notes = self.see(self.alice)["personal"]["content"]
        self.assertIn("I work on leases.", notes)
        self.assertIn(OLIVIAS_TIP, notes)

    def test_an_edit_made_while_a_chat_is_distilled_survives(self):
        """The model answers from the notes it read, which are stale by then."""
        self.distil(self.chat(self.alice), insights=[ALICES_SECRET])
        chat = self.chat(self.alice)

        async def _answer_after_alice_edits(prompt):
            self.assertIn(ALICES_SECRET, prompt)
            await sync_to_async(self.edit)(self.alice, "- Kept", personal=True)
            return SimpleNamespace(
                output=json.dumps({"collection_patterns": [OLIVIAS_TIP]})
            )

        summariser = AsyncMock()
        summariser.run.return_value.output = "A summary."
        curator = SimpleNamespace(run=_answer_after_alice_edits)
        with patch(
            "opencontractserver.llms.agents.pydantic_ai_factory.PydanticAIAgent",
            side_effect=[summariser, curator],
        ):
            async_to_sync(_curate_corpus_memory_async)(chat.pk)

        notes = self.see(self.alice)["personal"]["content"]
        self.assertNotIn(ALICES_SECRET, notes)
        self.assertIn("- Kept", notes)
        self.assertIn(OLIVIAS_TIP, notes)

    def test_a_reader_cannot_edit_shared_memory(self):
        self.share(self.olivia, OLIVIAS_TIP)
        recorded = CorpusMemoryRevision.objects.count()

        refused = self.edit(self.alice, "- planted", personal=False)

        self.assertEqual(refused, {"ok": False, "message": NOT_EDITABLE})
        self.assertIn(OLIVIAS_TIP, self.given_to_agent())
        self.assertEqual(CorpusMemoryRevision.objects.count(), recorded)

    def test_a_visitor_cannot_edit(self):
        Corpus.objects.filter(pk=self.room.pk).update(is_public=True)
        for personal in (True, False):
            result = self.run_as(
                VISITOR, UPDATE, personal=personal, content="x", baseVersion="x"
            )
            self.assertIn("errors", result)
        self.assertFalse(CorpusUserMemory.objects.exists())

    def test_a_collaborator_with_write_access_edits_shared_memory(self):
        self.share(self.olivia, OLIVIAS_TIP)
        set_permissions_for_obj_to_user(self.bob, self.room, [PermissionTypes.CRUD])

        self.assertTrue(self.edit(self.bob, "- Corrected", personal=False)["ok"])

        self.assertEqual(self.given_to_agent(), "- Corrected")
        self.assertEqual(self.see(self.alice)["shared"]["content"], "- Corrected")
        # The bookkeeping block survives, and the document stays the owner's.
        self.assertIn("curation_count", self.shared_memory())
        document = Corpus.objects.get(pk=self.room.pk).memory_document
        self.assertEqual(document.creator, self.olivia)

    def test_the_first_edit_starts_a_shared_memory(self):
        self.assertIsNone(self.room.memory_document_id)
        self.assertTrue(self.edit(self.olivia, OLIVIAS_TIP, personal=False)["ok"])
        self.assertEqual(self.given_to_agent(), OLIVIAS_TIP)

    def test_pasting_the_whole_document_back_does_not_double_its_bookkeeping(self):
        self.share(self.olivia, OLIVIAS_TIP)
        whole = self.shared_memory()
        self.edit(self.olivia, whole + "\n- Added", personal=False)
        self.assertEqual(self.shared_memory().count("curation_count"), 1)
        self.assertIn("- Added", self.given_to_agent())

    def test_a_section_missing_after_an_edit_returns_when_it_is_needed(self):
        self.edit(self.olivia, "- Kept", personal=False)
        self.share(self.olivia, OLIVIAS_TIP)
        self.assertEqual(
            self.given_to_agent(),
            f"- Kept\n\n## Collection Patterns\n\n{OLIVIAS_TIP}",
        )

    def test_an_edit_based_on_an_old_version_is_refused(self):
        self.share(self.olivia, "- First")
        opened = self.see(self.olivia)["shared"]["version"]
        self.share(self.olivia, "- Second")

        refused = self.edit(self.olivia, "- Mine", personal=False, version=opened)

        self.assertFalse(refused["ok"])
        self.assertIn("changed while you were editing", refused["message"])
        self.assertIn("- Second", self.given_to_agent())
        # Saving again from the version now shown goes through.
        self.assertTrue(self.edit(self.olivia, "- Mine", personal=False)["ok"])

    def test_a_memory_has_a_maximum_length(self):
        refused = self.edit(self.alice, "x" * (MEMORY_MAX_LENGTH + 1), personal=True)
        self.assertFalse(refused["ok"])
        self.assertIn("50,000", refused["message"])
        self.assertEqual(self.see(self.alice)["personal"]["content"], "")

    def test_the_fullest_curated_notes_can_still_be_corrected(self):
        lines = [
            f"- {number:04d} ".ljust(MEMORY_INSIGHT_MAX_LENGTH, "x")
            for number in range(PERSONAL_MEMORY_MAX_INSIGHTS_PER_SECTION * 2)
        ]
        half = len(lines) // 2
        full = "\n".join(
            ["## Collection Patterns", "", *lines[:half], ""]
            + ["## Query Patterns", "", *lines[half:]]
        )
        self.assertTrue(self.edit(self.alice, full, personal=True)["ok"])

    def test_a_storage_failure_never_replaces_the_shared_memory(self):
        self.share(self.olivia, OLIVIAS_TIP)
        with (
            patch(
                "opencontractserver.agents.memory.read_field_file_text",
                side_effect=OSError("storage is down"),
            ),
            self.assertRaises(OSError),
        ):
            self.share(self.olivia, "- Second")
        self.assertIn(OLIVIAS_TIP, self.given_to_agent())


class EveryChangeIsRecorded(MemoryTab):
    def test_history_says_who_changed_what_and_whether_an_agent_wrote_it(self):
        self.distil(self.chat(self.alice), insights=[ALICES_SECRET])
        self.edit(self.alice, "## Collection Patterns\n\n- Neutral", personal=True)

        edited, learned = self.history(self.alice, personal=True)

        self.assertFalse(edited["byAgent"])
        self.assertTrue(learned["byAgent"])
        for change in (edited, learned):
            self.assertEqual(change["author"], {"slug": self.alice.slug})
        self.assertIn(f"-{ALICES_SECRET}", edited["diff"].split("\n"))
        self.assertIn("+- Neutral", edited["diff"].split("\n"))
        self.assertIn(f"+{ALICES_SECRET}", learned["diff"].split("\n"))

    def test_shared_history_covers_the_tool_and_the_editor(self):
        self.share(self.olivia, OLIVIAS_TIP)
        self.edit(self.olivia, "- Rewritten", personal=False)
        self.assertEqual(
            [change["byAgent"] for change in self.history(self.olivia, personal=False)],
            [False, True],
        )

    def test_the_first_edit_records_what_an_old_memory_said(self):
        """Memories written before history existed lose nothing when edited."""
        CorpusUserMemory.objects.create(
            corpus=self.room, user=self.alice, content=ALICES_SECRET
        )
        self.edit(self.alice, "", personal=True)
        (change,) = self.history(self.alice, personal=True)
        self.assertIn(f"-{ALICES_SECRET}", change["diff"].split("\n"))

    def test_saving_without_a_change_records_nothing(self):
        self.edit(self.alice, "- Same", personal=True)
        self.edit(self.alice, "- Same\n", personal=True)
        self.assertEqual(len(self.history(self.alice, personal=True)), 1)

    def test_text_removed_from_shared_memory_is_hidden_from_readers(self):
        self.share(self.olivia, ALICES_SECRET)
        self.edit(self.olivia, "- Cleaned up", personal=False)

        self.assertIn(
            ALICES_SECRET, json.dumps(self.history(self.olivia, personal=False))
        )
        self.assertEqual(self.history(self.alice, personal=False), [])
        self.assertNotIn(ALICES_SECRET, json.dumps(self.see(self.alice)))

    def test_personal_and_shared_histories_do_not_mix(self):
        self.edit(self.olivia, "- Private", personal=True)
        self.edit(self.olivia, "- Shared", personal=False)
        for personal, expected in ((True, "+- Private"), (False, "+- Shared")):
            (change,) = self.history(self.olivia, personal=personal)
            self.assertIn(expected, change["diff"].split("\n"))

    def test_only_the_latest_changes_are_listed_and_the_rest_are_kept(self):
        for number in range(MEMORY_HISTORY_LIMIT + 1):
            write_memory(self.room, f"- {number}", self.alice, self.alice.pk)
        listed = self.history(self.alice, personal=True)
        self.assertEqual(len(listed), MEMORY_HISTORY_LIMIT)
        self.assertIn(f"+- {MEMORY_HISTORY_LIMIT}", listed[0]["diff"].split("\n"))
        self.assertEqual(CorpusMemoryRevision.objects.count(), MEMORY_HISTORY_LIMIT + 1)

    def test_a_shared_change_outlives_the_account_that_made_it(self):
        set_permissions_for_obj_to_user(self.bob, self.room, [PermissionTypes.CRUD])
        self.edit(self.bob, "- From Bob", personal=False)
        self.bob.delete()
        (change,) = self.history(self.olivia, personal=False)
        self.assertIsNone(change["author"])
        self.assertIn("+- From Bob", change["diff"].split("\n"))

    def test_deleting_a_personal_memory_deletes_its_history(self):
        self.edit(self.alice, ALICES_SECRET, personal=True)
        self.edit(self.olivia, OLIVIAS_TIP, personal=False)
        CorpusUserMemory.objects.get(user=self.alice).delete()
        (left,) = CorpusMemoryRevision.objects.all()
        self.assertIsNone(left.personal_memory)

    def test_staff_cannot_read_a_change(self):
        self.edit(self.alice, ALICES_SECRET, personal=True)
        self.assertNotIn("Nightingale", str(CorpusMemoryRevision.objects.get()))
        self.assertNotIn(CorpusMemoryRevision, admin.site._registry)

    def test_a_diff_holds_only_marked_lines(self):
        """A removed line that starts with dashes is not taken for a header."""
        self.assertEqual(
            diff_memory("same\n-- old", "same\n++ new").split("\n"),
            ["@@ -2 +2 @@", "--- old", "+++ new"],
        )


class TheSharedMemoryIsNotADocumentOfTheCorpus(MemoryTab):
    """People find it in the Memory tab, so no list of documents shows it.

    The room also holds a markdown file that is a document, which must stay.
    """

    def setUp(self):
        super().setUp()
        self.notes, _, _ = self.room.import_content(
            content=b"# Notes",
            user=self.olivia,
            filename="notes.md",
            file_type=MARKDOWN_MIME_TYPE,
            title=NOTES,
        )
        self.share(self.olivia, OLIVIAS_TIP)
        self.room.refresh_from_db()

    def titles(self, user, query, field="documents"):
        result = self.run_as(user, query)
        self.assertNotIn("errors", result)
        return [edge["node"]["title"] for edge in result["data"][field]["edges"]]

    def total(self, user, query):
        return self.run_as(user, query)["data"]["documentStats"]["totalDocs"]

    def test_the_corpus_neither_lists_nor_counts_it(self):
        for user in (self.olivia, self.alice):
            with self.subTest(user=user.username):
                self.assertEqual(self.titles(user, CORPUS_DOCUMENTS), [NOTES])
                self.assertEqual(self.total(user, CORPUS_DOCUMENTS), 1)
        self.assertEqual(self.room.document_count(), 1)

    def test_the_owner_does_not_meet_it_among_their_own_documents(self):
        """There they could delete it, and with it everyone's shared memory."""
        self.assertEqual(self.titles(self.olivia, ALL_DOCUMENTS), [NOTES])
        self.assertEqual(self.total(self.olivia, ALL_DOCUMENTS), 1)
        mentions = self.titles(self.olivia, ALL_DOCUMENTS, "searchDocumentsForMention")
        self.assertEqual(mentions, [NOTES])

    def test_an_mcp_client_does_not_meet_it(self):
        mcp = {"corpus_slug": self.room.slug, "user": self.alice}
        self.assertEqual(get_corpus_info(**mcp)["document_count"], 1)
        self.assertNotIn("Corpus Memory", json.dumps(list_documents(**mcp)))

    def test_a_copy_of_the_corpus_leaves_it_out(self):
        copied = collect_corpus_objects(self.room).document_ids
        self.assertEqual(list(copied), [self.notes.pk])

    def file_in_corpus(self, content):
        """Import a memory into the room's documents, as earlier versions did."""
        document, _, _ = self.room.import_content(
            content=content.encode(),
            user=self.olivia,
            filename="corpus_memory.md",
            file_type=MARKDOWN_MIME_TYPE,
            title="Corpus Memory",
            is_public=True,
        )
        return document

    def migrate(self):
        migration = import_module(
            "opencontractserver.corpuses.migrations.0061_unfile_memory_documents"
        )
        migration.unfile_memory_documents(apps, connection.schema_editor())

    def delete_corpus(self):
        room = Corpus.objects.get(pk=self.room.pk)
        self.assertTrue(CorpusService.delete_corpus(self.olivia, room).ok)

    def test_a_memory_filed_by_an_earlier_version_is_taken_out(self):
        """The migration unfiles the memory and touches nothing else."""
        memory = self.file_in_corpus(OLIVIAS_TIP)
        Corpus.objects.filter(pk=self.room.pk).update(memory_document=memory)
        self.assertIn(memory, self.room._get_active_documents(include_caml=True))

        self.migrate()

        self.assertEqual(self.titles(self.olivia, CORPUS_DOCUMENTS), [NOTES])
        self.assertFalse(DocumentPath.objects.filter(document=memory).exists())
        # Making the corpus private would no longer reach a public document.
        self.assertFalse(Document.objects.get(pk=memory.pk).is_public)
        self.assertIn(OLIVIAS_TIP, self.see(self.alice)["shared"]["content"])

    def test_a_file_someone_uploaded_over_the_memory_is_kept(self):
        memory = self.file_in_corpus(OLIVIAS_TIP)
        Corpus.objects.filter(pk=self.room.pk).update(memory_document=memory)
        upload = self.file_in_corpus("Olivia's own file")
        self.assertNotEqual(upload, memory)

        self.migrate()

        listed = self.room._get_active_documents(include_caml=True)
        self.assertCountEqual(listed, [self.notes, upload])
        self.assertIn(OLIVIAS_TIP, self.see(self.alice)["shared"]["content"])

        self.delete_corpus()
        self.assertTrue(Document.objects.filter(pk=upload.pk).exists())

    def test_it_is_deleted_with_the_corpus(self):
        """A document stays when its corpus goes. The memory is not one."""
        self.delete_corpus()
        self.assertEqual(self.titles(self.olivia, ALL_DOCUMENTS), [NOTES])
        self.assertFalse(Document.objects.filter(title="Corpus Memory").exists())

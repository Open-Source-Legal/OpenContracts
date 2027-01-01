"""Agent tools and MCP show and change what the person they act for may."""

import inspect
import json
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

from asgiref.sync import async_to_sync
from django.core.exceptions import ObjectDoesNotExist
from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from walls import barriers

from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import Annotation, Note
from opencontractserver.annotations.services import NoteService
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import CorpusDocumentService, CorpusService
from opencontractserver.documents.models import Document
from opencontractserver.extracts.models import Extract, Fieldset
from opencontractserver.llms.tools.core_tools import (
    add_document_note,
    duplicate_annotations_with_label,
    get_corpus_description,
)
from opencontractserver.llms.tools.moderation_tools import (
    get_message_content,
    get_thread_context,
    get_thread_messages,
)
from opencontractserver.llms.tools.pydantic_ai_tools import (
    PydanticAIDependencies,
    PydanticAIToolFactory,
)
from opencontractserver.llms.tools.tool_factory import build_inject_params_for_context
from opencontractserver.llms.tools.tool_registry import ToolFunctionRegistry
from opencontractserver.mcp import resources as mcp_resources
from opencontractserver.mcp import tools as mcp_tools
from opencontractserver.shared.services import BaseService
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.permissioning.test_private_names import NamesTestCase
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)

enforced = override_settings(WALLS_ENFORCE_WALLS=True)


class ThreadTestCase(NamesTestCase):
    """``owner`` has started a thread about the corpus, and ``colleague`` replied."""

    thread: Conversation
    question: ChatMessage
    reply: ChatMessage

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.thread = Conversation.objects.create(
            title="Rent",
            chat_with_corpus=cls.corpus,
            conversation_type=ConversationTypeChoices.THREAD,
            creator=cls.owner,
        )
        cls.question = cls.say("How much is it?", cls.owner)
        cls.reply = cls.say("Ten", cls.colleague, cls.question)

    @classmethod
    def say(cls, text, creator, parent=None):
        return ChatMessage.objects.create(
            conversation=cls.thread,
            content=text,
            msg_type="HUMAN",
            creator=creator,
            parent_message=parent,
        )


class ThreadMessagesToolTests(ThreadTestCase):
    def read(self, user):
        shown = get_thread_messages(self.thread.pk, user.pk if user else None)
        return [message["content"] for message in shown]

    def test_it_lists_the_messages_for_whoever_reads_the_thread(self):
        everything = ["Ten", "How much is it?"]
        self.assertEqual(self.read(self.owner), everything)
        for user in (self.colleague, None):  # One of them wrote in it.
            with self.subTest(user=user):
                with self.assertRaisesMessage(ValueError, "does not exist"):
                    self.read(user)
        grant(self.colleague, self.corpus, [P.READ])
        self.assertEqual(self.read(self.colleague), everything)

    def test_a_deleted_message_is_closed_to_everyone(self):
        grant(self.colleague, self.corpus, [P.READ])
        self.question.soft_delete_message(moderator=self.owner, reason="Off topic")
        for user in (self.owner, self.colleague):
            with self.subTest(user=user.slug):
                self.assertEqual(self.read(user), ["Ten"])

    @enforced
    def test_a_message_behind_a_wall_is_left_out(self):
        grant(self.colleague, self.corpus, [P.READ])
        barriers.screen("S", parties=[self.colleague], objects=[self.question])
        self.assertEqual(self.read(self.colleague), ["Ten"])
        self.assertEqual(len(self.read(self.owner)), 2)

    def test_replies_are_counted_for_the_reader(self):
        mine = self.say("When does it end?", self.colleague)
        self.say("In May", self.owner, mine)
        self.say("Or June", self.owner, mine).soft_delete_message(self.owner)

        def count(user):
            return get_message_content(mine.pk, user.pk)["reply_count"]

        self.assertEqual(count(self.owner), 1)
        self.assertEqual(count(self.colleague), 0)  # Reads their own message only.
        grant(self.colleague, self.corpus, [P.READ])
        self.assertEqual(count(self.colleague), 1)

    @enforced
    def test_the_size_of_a_thread_is_what_the_reader_can_read(self):
        grant(self.colleague, self.corpus, [P.READ])
        self.say("Since when?", self.owner).soft_delete_message(self.owner)
        barriers.screen("S", parties=[self.colleague], objects=[self.question])
        for user, count in ((self.owner, 2), (self.colleague, 1)):
            with self.subTest(user=user.slug):
                shown = get_thread_context(self.thread.pk, user.pk)
                self.assertEqual(shown["message_count"], count)
                (listed,) = mcp_tools.list_threads(
                    str(self.corpus.slug), creator_slug=self.owner.slug, user=user
                )["threads"]
                self.assertEqual(listed["message_count"], count)

    def test_the_framework_names_the_reader(self):
        """The model sees neither ``user_id`` nor a way to ask for deleted messages."""
        for name, left in (
            ("get_thread_messages", {"thread_id", "limit"}),
            ("get_corpus_description", {"truncate_length", "from_start"}),
        ):
            tool = ToolFunctionRegistry.get().to_core_tool(name)
            assert tool is not None
            with self.subTest(tool=name):
                injected = build_inject_params_for_context(
                    tool, corpus_id=self.corpus.pk, user_id=self.owner.pk
                )
                self.assertEqual(injected["user_id"], self.owner.pk)
                wrapped = PydanticAIToolFactory.create_tool(tool, injected)
                self.assertEqual(
                    set(inspect.signature(wrapped).parameters) - {"ctx"}, left
                )


class DuplicatedAnnotationTests(NamesTestCase):
    """A copy of a private result has the readers of the original."""

    def setUp(self):
        analyzer = Analyzer.objects.create(
            id="terms", description="Terms", task_name="terms", creator=self.owner
        )
        self.sources = {
            "created_by_analysis": Analysis.objects.create(
                analyzer=analyzer, analyzed_corpus=self.corpus, creator=self.owner
            ),
            "created_by_extract": Extract.objects.create(
                name="Terms",
                corpus=self.corpus,
                fieldset=Fieldset.objects.create(name="Terms", creator=self.owner),
                creator=self.owner,
            ),
        }
        grant(self.colleague, self.corpus, [P.READ])

    def copy(self, **source):
        original = Annotation.objects.create(
            document=self.document,
            corpus=self.corpus,
            raw_text="Ten",
            creator=self.owner,
            **source,
        )
        (pk,) = duplicate_annotations_with_label(
            [original.pk], new_label_text="Rent", creator_id=self.owner.pk
        )
        return original, Annotation.objects.get(pk=pk)

    def test_the_copy_keeps_the_analysis_or_extract_that_made_the_original(self):
        for field, source in self.sources.items():
            with self.subTest(field=field):
                original, copy = self.copy(**{field: source})
                self.assertEqual(copy.annotation_label.text, "Rent")
                for name in self.sources:
                    self.assertEqual(getattr(copy, name), getattr(original, name))

                def readable(row):
                    return BaseService.is_readable(Annotation, row.pk, self.colleague)

                self.assertEqual([readable(original), readable(copy)], [False] * 2)
                grant(self.colleague, source, [P.READ])
                self.assertEqual([readable(original), readable(copy)], [True] * 2)

    def test_the_copy_of_an_ordinary_annotation_is_ordinary(self):
        _, copy = self.copy()
        self.assertIsNone(copy.created_by_analysis)
        self.assertIsNone(copy.created_by_extract)
        self.assertTrue(BaseService.is_readable(Annotation, copy.pk, self.colleague))


CREATE_NOTE = """mutation($document: ID!, $corpus: ID, $parent: ID) {
    createNote(documentId: $document, corpusId: $corpus, parentId: $parent,
               title: "Rent", content: "Ten") { ok message obj { title } }
}"""


class NewNoteTests(NamesTestCase):
    """GraphQL and the agent tool write notes by one rule."""

    def mutate(self, user, corpus=None, document=None, parent=None):
        return execute_as(
            user,
            CREATE_NOTE,
            document=self.gid(document or self.document),
            corpus=corpus and self.gid(corpus),
            parent=parent and self.gid(parent),
        )["createNote"]

    def test_an_id_that_means_nothing_finds_nothing(self):
        place = {"document": self.gid(self.document), "corpus": self.gid(self.corpus)}
        for name, message in (
            ("corpus", NoteService.CORPUS_NOT_FOUND),
            ("parent", NoteService.PARENT_NOT_FOUND),
        ):
            with self.subTest(name):
                variables = {**place, name: "!"}
                answer = execute_as(self.owner, CREATE_NOTE, **variables)["createNote"]
                self.assertFalse(answer["ok"])
                self.assertEqual(answer["message"], message)

    def tool(self, user, corpus=None, document=None):
        return add_document_note(
            document_id=(document or self.document).pk,
            corpus_id=corpus.pk if corpus else None,
            title="Rent",
            content="Ten",
            creator_id=user.pk,
        )

    def test_both_ask_for_the_same_rights(self):
        for document, corpus, alone, in_corpus in (
            ([], [], False, False),
            ([P.READ], [P.READ], False, False),
            ([P.CRUD], [P.READ], True, False),
            ([], [P.READ, P.CREATE], False, False),
            ([P.READ], [P.READ, P.CREATE], False, True),
            ([P.CRUD], [P.CRUD], True, True),
        ):
            grant(self.colleague, self.document, document)
            grant(self.colleague, self.corpus, corpus)
            for where, allowed in ((None, alone), (self.corpus, in_corpus)):
                with self.subTest(document=document, corpus=corpus, where=where):
                    answer = self.mutate(self.colleague, where)
                    self.assertEqual(answer["ok"], allowed, answer)
                    # Both say the same.
                    expected = (
                        nullcontext()
                        if allowed
                        else self.assertRaisesMessage(ValueError, answer["message"])
                    )
                    with expected:
                        note = self.tool(self.colleague, where)
                        self.assertEqual(note.creator, self.colleague)
                        self.assertEqual(note.corpus, where)

    def test_a_document_that_the_corpus_does_not_hold(self):
        loose = Document.objects.create(title="Loose", creator=self.owner)
        self.assertEqual(
            self.mutate(self.owner, self.corpus, loose)["message"], "Corpus not found."
        )
        with self.assertRaisesMessage(ValueError, "Corpus not found."):
            self.tool(self.owner, self.corpus, loose)
        self.assertFalse(Note.objects.exists())

    def test_the_answers_of_the_mutation(self):
        parent = Note.objects.create(
            title="Terms", document=self.document, creator=self.owner
        )
        answer = self.mutate(self.owner, parent=parent)
        self.assertEqual(
            answer,
            {
                "ok": True,
                "message": "Note created successfully!",
                "obj": {"title": "Rent"},
            },
        )
        self.assertEqual(Note.objects.get(title="Rent").parent, parent)
        other = self.file(self.corpus, "Another lease", self.owner)
        elsewhere = Note.objects.create(
            title="Terms", document=other, creator=self.owner
        )
        for arguments, message in (
            # The parent is not in the corpus, or not on this document.
            ({"corpus": self.corpus, "parent": parent}, NoteService.PARENT_NOT_FOUND),
            ({"parent": elsewhere}, NoteService.PARENT_NOT_FOUND),
            ({"corpus": self.corpus}, NoteService.CORPUS_NOT_FOUND),
            ({}, NoteService.DOCUMENT_NOT_FOUND),
        ):
            user = self.owner if "parent" in arguments else self.colleague
            with self.subTest(message=message):
                answer = self.mutate(user, **arguments)
                self.assertEqual(answer, {"ok": False, "message": message, "obj": None})


class AddNoteToolTests(TransactionTestCase):
    """The whole tool, as an agent calls it. It queries from a worker thread."""

    def test_it_returns_the_note_that_it_wrote(self):
        user = User.objects.create_user("writer")
        corpus = Corpus.objects.create(title="Leases", creator=user)
        document = corpus.add_document(
            document=Document.objects.create(title="Lease", creator=user), user=user
        )[0]
        core = ToolFunctionRegistry.get().to_core_tool("add_document_note")
        assert core is not None
        context = {
            "user_id": user.pk,
            "corpus_id": corpus.pk,
            "document_id": document.pk,
        }
        tool = PydanticAIToolFactory.create_tool(
            core, inject_params=build_inject_params_for_context(core, **context)
        )
        deps = PydanticAIDependencies(**context, skip_approval_gate=True)
        answer = async_to_sync(tool)(
            SimpleNamespace(deps=deps), title="Rent", content="Ten"
        )
        note = Note.objects.get()
        self.assertEqual(answer, {"note_id": note.pk})
        self.assertEqual(
            (note.document, note.corpus, note.creator), (document, corpus, user)
        )


class McpThreadTests(ThreadTestCase):
    def setUp(self):
        grant(self.colleague, self.corpus, [P.READ])

    def place(self, corpus, user) -> dict[str, Any]:
        return {
            "corpus_slug": corpus.slug,
            "creator_slug": self.owner.slug,
            "user": user,
        }

    def trees(self, user):
        """The thread from the tool, and from the resource."""
        tool = mcp_tools.get_thread_messages(
            thread_id=self.thread.pk, **self.place(self.corpus, user)
        )
        resource = json.loads(
            mcp_resources.get_thread_resource(
                f"{self.owner.slug}/{self.corpus.slug}", self.thread.pk, user=user
            )
        )
        return tool["messages"], resource["messages"]

    def outline(self, messages):
        return [
            (message["content"], self.outline(message["replies"]))
            for message in messages
        ]

    def check(self, user, expected):
        for surface, messages in zip(("tool", "resource"), self.trees(user)):
            with self.subTest(surface=surface, user=user.slug):
                self.assertEqual(self.outline(messages), expected)

    def test_replies_stand_below_what_they_answer(self):
        self.say("Since when?", self.owner, self.reply)
        self.say("Euros", self.colleague, self.question)
        for user in (self.owner, self.colleague):
            self.check(
                user,
                [
                    (
                        "How much is it?",
                        [("Ten", [("Since when?", [])]), ("Euros", [])],
                    )
                ],
            )

    def test_a_reply_to_a_deleted_message_stands_at_the_top(self):
        self.say("Since when?", self.owner, self.reply)
        self.reply.soft_delete_message(moderator=self.owner, reason="Off topic")
        for user in (self.owner, self.colleague):
            self.check(user, [("How much is it?", []), ("Since when?", [])])

    @enforced
    def test_a_reply_behind_a_wall_is_left_out(self):
        barriers.screen("S", parties=[self.colleague], objects=[self.reply])
        self.check(self.colleague, [("How much is it?", [])])
        self.check(self.owner, [("How much is it?", [("Ten", [])])])

    def test_deep_replies_are_announced(self):
        last = self.reply
        for depth in range(2, 5):
            last = self.say(f"Depth {depth}", self.owner, last)
        for messages in self.trees(self.colleague):
            (message,) = messages
            for _ in range(3):
                self.assertNotIn("has_more_replies", message)
                (message,) = message["replies"]
            self.assertEqual(message["content"], "Depth 3")
            self.assertEqual(message["replies"], [])
            self.assertTrue(message["has_more_replies"])

    def test_more_replies_take_no_more_queries(self):
        def queries():
            with CaptureQueriesContext(connection) as captured:
                self.trees(self.colleague)
            return len(captured)

        before = queries()
        last = self.reply
        for number in range(6):
            last = self.say(f"Reply {number}", self.owner, last)
            self.say(f"Aside {number}", self.owner, self.question)
        self.assertEqual(queries(), before)

    def test_more_threads_take_no_more_queries(self):
        place = self.place(self.corpus, self.colleague)

        def queries():
            with CaptureQueriesContext(connection) as captured:
                mcp_tools.list_threads(**place)
            return len(captured)

        before = queries()
        for title in ("Term", "Deposit", "Heating"):
            Conversation.objects.create(
                title=title,
                chat_with_corpus=self.corpus,
                conversation_type=ConversationTypeChoices.THREAD,
                creator=self.owner,
            )
        self.assertEqual(queries(), before)
        counts = {
            thread["title"]: thread["message_count"]
            for thread in mcp_tools.list_threads(**place)["threads"]
        }
        self.assertEqual(counts, {"Rent": 2, "Term": 0, "Deposit": 0, "Heating": 0})

    def test_every_surface_finds_the_threads_of_this_corpus_only(self):
        elsewhere = self.make_corpus("Other", self.owner)
        grant(self.colleague, elsewhere, [P.READ])
        for corpus, found in ((self.corpus, [str(self.thread.pk)]), (elsewhere, [])):
            listed = mcp_tools.list_threads(**self.place(corpus, self.colleague))
            self.assertEqual([thread["id"] for thread in listed["threads"]], found)
        place = self.place(elsewhere, self.colleague)
        address = f"{self.owner.slug}/{elsewhere.slug}"
        for read in (
            lambda: mcp_tools.get_thread_messages(thread_id=self.thread.pk, **place),
            lambda: mcp_tools.create_thread_message(
                thread_id=self.thread.pk, content="Hi", **place
            ),
            lambda: mcp_resources.get_thread_resource(
                address, self.thread.pk, user=self.colleague
            ),
        ):
            with self.assertRaises(ObjectDoesNotExist):
                read()


class CorpusDescriptionToolTests(NamesTestCase):
    def setUp(self):
        with self.captureOnCommitCallbacks(execute=True):
            result = CorpusService.update_description(
                self.owner, self.corpus, "# Leases"
            )
        assert result.ok, result.error

    def read(self, user):
        return get_corpus_description(self.corpus.pk, user_id=user.pk if user else None)

    def test_it_is_for_whoever_reads_the_corpus(self):
        self.assertEqual(self.read(self.owner), "# Leases")
        for user in (self.colleague, None):
            with self.subTest(user=user):
                with self.assertRaisesMessage(ValueError, "does not exist"):
                    self.read(user)
        grant(self.colleague, self.corpus, [P.READ])
        self.assertEqual(self.read(self.colleague), "# Leases")
        Corpus.objects.filter(pk=self.corpus.pk).update(is_public=True)
        self.assertEqual(self.read(None), "# Leases")

    @enforced
    def test_an_article_behind_a_wall_reads_as_none(self):
        grant(self.colleague, self.corpus, [P.READ])
        article = CorpusDocumentService.get_corpus_caml_articles(
            self.owner, self.corpus
        ).get()
        barriers.screen("S", parties=[self.colleague], objects=[article])
        self.assertEqual(self.read(self.colleague), "")
        self.assertEqual(self.read(self.owner), "# Leases")

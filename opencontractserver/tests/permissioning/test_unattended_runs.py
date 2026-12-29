"""What an agent reaches when a corpus action runs it with nobody watching."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.contrib.auth.models import AnonymousUser
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from walls.models import AuditEvent

from opencontractserver.agents.models import AgentActionResult, AgentConfiguration
from opencontractserver.agents.services import AgentConfigurationService
from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import Annotation, AnnotationLabel, Note
from opencontractserver.constants.permissioning import WRITE_REFUSED
from opencontractserver.constants.tools import MODERATION_TOOL_ACTIONS
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    CorpusModerator,
)
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
    CorpusFolder,
    CorpusGroup,
)
from opencontractserver.corpuses.services import (
    CorpusDocumentService,
    DocumentLifecycleService,
    FolderCRUDService,
)
from opencontractserver.documents.models import Document
from opencontractserver.enrichment.services import EnrichmentService
from opencontractserver.enrichment.services.authority_permissions import (
    LLM_TIER_DENIED,
)
from opencontractserver.llms import agents
from opencontractserver.llms.tools.core_tools.documents import delete_document
from opencontractserver.llms.tools.pydantic_ai_tools import (
    PydanticAIDependencies,
    PydanticAIToolFactory,
)
from opencontractserver.llms.tools.tool_factory import (
    build_inject_params_for_context,
)
from opencontractserver.llms.tools.tool_registry import ToolFunctionRegistry
from opencontractserver.shared.services.authorization.corpus_actions import (
    RunScope,
    runnable_tools,
)
from opencontractserver.tasks.agent_tasks import (
    run_agent_corpus_action,
    run_agent_thread_action,
)
from opencontractserver.tests.helpers import execute_as
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)


def private_result(corpus, document, creator):
    """An annotation that only ``creator`` can read: their analysis made it."""
    analyzer = Analyzer.objects.create(
        id="terms", description="Terms", task_name="terms", creator=creator
    )
    analysis = Analysis.objects.create(
        analyzer=analyzer, analyzed_corpus=corpus, creator=creator
    )
    return Annotation.objects.create(
        document=document,
        corpus=corpus,
        raw_text="Privileged rent finding",
        creator=creator,
        created_by_analysis=analysis,
    )


def agent_with(creator, *tools):
    return AgentConfiguration.objects.create(
        name="Agent",
        system_instructions="Help",
        scope="GLOBAL",
        creator=creator,
        available_tools=tools,
    )


class RunnableToolsTests(SimpleTestCase):
    """``pre_authorized_tools`` answers the approval prompt in advance."""

    def run_with(self, names, authorized=None, marked=None):
        action = SimpleNamespace(
            pre_authorized_tools=authorized,
            agent_config=SimpleNamespace(permission_required_tools=marked),
        )
        return runnable_tools(action, names)

    def test_configured_tools_run_when_nothing_is_listed(self):
        names = ["get_thread_messages", "lock_thread"]
        self.assertEqual(self.run_with(names), names)

    def test_a_list_covers_only_the_tools_on_it(self):
        self.assertEqual(
            self.run_with(
                ["get_thread_messages", "lock_thread", "delete_message"],
                authorized=["lock_thread"],
            ),
            ["get_thread_messages", "lock_thread"],
        )

    def test_agent_marked_tools_need_an_explicit_entry(self):
        names = ["get_thread_messages", "lock_thread"]
        self.assertEqual(
            self.run_with(names, marked=["get_thread_messages"]), ["lock_thread"]
        )
        self.assertEqual(
            self.run_with(names, ["get_thread_messages"], ["get_thread_messages"]),
            ["get_thread_messages"],
        )

    def test_aliases_and_built_in_tools_need_an_entry_too(self):
        names = ["load_document_text", "upload_text_document", "duplicate_annotations"]
        upload = "create_or_update_text_document"
        self.assertEqual(self.run_with(names, ["load_document_text"]), names[:1])
        self.assertEqual(
            self.run_with(names, ["upload_text_document"]), [names[0], upload]
        )
        self.assertEqual(self.run_with(names, marked=[upload]), [names[0], names[2]])

    def test_an_inline_action_has_no_agent_config(self):
        action = SimpleNamespace(pre_authorized_tools=None, agent_config=None)
        self.assertEqual(runnable_tools(action, ["lock_thread"]), ["lock_thread"])


class RunScopeTests(TestCase):
    def setUp(self):
        self.installer = User.objects.create_user(username="installer")
        self.poster = User.objects.create_user(username="poster")
        self.corpus = Corpus.objects.create(title="Forum", creator=self.installer)
        self.other = Corpus.objects.create(title="Private", creator=self.poster)
        self.document = self.add_document(self.corpus)
        self.other_document = self.add_document(self.other)
        self.thread = self.discussion(self.corpus, "thread")
        self.scope = RunScope(
            corpus_id=self.corpus.pk,
            installer_id=self.installer.pk,
            actor_id=self.poster.pk,
            thread_id=self.thread.pk,
        )

    def add_document(self, corpus):
        document = Document.objects.create(title="Doc", creator=corpus.creator)
        return corpus.add_document(document=document, user=corpus.creator)[0]

    def discussion(self, corpus, kind, **fields):
        return Conversation.objects.create(
            title=kind,
            creator=self.poster,
            chat_with_corpus=corpus,
            conversation_type=kind,
            **fields,
        )

    def test_rows_of_the_corpus_only(self):
        about_document = self.discussion(
            self.corpus, "thread", chat_with_document=self.document
        )
        for inside, outside in (
            (self.corpus, self.other),
            (self.document, self.other_document),
            (self.thread, self.discussion(self.corpus, "chat")),
            (self.thread, self.discussion(self.other, "thread")),
            (self.thread, about_document),
        ):
            with self.subTest(outside=str(outside)):
                model = type(inside)
                self.assertTrue(self.scope.covers(model, [inside.pk]))
                self.assertFalse(self.scope.covers(model, [outside.pk]))
                self.assertFalse(self.scope.covers(model, [inside.pk, outside.pk]))

    def test_messages_follow_their_thread(self):
        inside, outside = (
            ChatMessage.objects.create(
                conversation=thread, creator=self.poster, msg_type="HUMAN", content="Hi"
            )
            for thread in (self.thread, self.discussion(self.corpus, "chat"))
        )
        self.assertTrue(self.scope.covers(ChatMessage, [inside.pk]))
        self.assertFalse(self.scope.covers(ChatMessage, [outside.pk]))

    def test_rows_of_any_other_kind_are_outside(self):
        self.assertFalse(self.scope.covers(User, [self.poster.pk]))

    def test_trashed_documents_leave_the_scope(self):
        self.corpus.remove_document(document=self.document, user=self.installer)
        self.assertFalse(self.scope.covers(Document, [self.document.pk]))

    def test_rows_are_shared_unless_their_source_is_private(self):
        grant(self.poster, self.corpus, [P.READ])
        label = AnnotationLabel.objects.create(text="Term", creator=self.poster)
        shared, elsewhere = (
            Annotation.objects.create(
                document=document,
                corpus=corpus,
                annotation_label=label,
                raw_text="Text",
                creator=self.poster,
            )
            for corpus, document in (
                (self.corpus, self.document),
                (self.other, self.other_document),
            )
        )
        note = Note.objects.create(
            document=self.document, corpus=self.corpus, creator=self.poster
        )
        private = private_result(self.corpus, self.document, self.poster)
        # The admin behind an installation-wide action cannot read this corpus.
        admin = User.objects.create_superuser(username="site-admin", password="x")
        self.assertFalse(self.corpus.user_can(admin, P.READ))
        admins_scope = RunScope(self.corpus.pk, admin.pk, self.poster.pk)
        for scope in (self.scope, admins_scope):
            self.assertTrue(scope.covers(Annotation, [shared.pk]))
            self.assertTrue(scope.covers(Note, [note.pk]))
            self.assertFalse(scope.covers(Annotation, [elsewhere.pk]))
            self.assertFalse(scope.covers(Annotation, [private.pk]))

    def test_actor_scoped_tools_are_for_the_installers_own_runs(self):
        self.assertFalse(self.scope.allows_tool("search_across_corpora"))
        self.assertTrue(self.scope.allows_tool("get_thread_messages"))
        own = RunScope(self.corpus.pk, self.installer.pk, self.installer.pk)
        self.assertTrue(own.allows_tool("search_across_corpora"))
        self.assertFalse(own.allows_tool("crawl_authorities"))


class ToolTargetTests(TransactionTestCase):
    """The tool wrapper, called the way the model calls it.

    Thread tools query from a worker thread, so the rows have to be committed.
    """

    def setUp(self):
        self.user = User.objects.create_user(username="actor")
        self.corpus = Corpus.objects.create(title="Forum", creator=self.user)
        self.thread = Conversation.objects.create(
            title="Thread",
            creator=self.user,
            chat_with_corpus=self.corpus,
            conversation_type="thread",
        )

    def call(self, name, user, arguments, corpus=None, document=None, scope=None):
        core = ToolFunctionRegistry.get().to_core_tool(name)
        assert core is not None
        context = {
            "user_id": user.pk,
            "corpus_id": (corpus or self.corpus).pk,
            "document_id": document.pk if document else None,
        }
        tool = PydanticAIToolFactory.create_tool(
            core,
            inject_params=build_inject_params_for_context(
                core, **context, run_scope=scope
            ),
        )
        deps = PydanticAIDependencies(
            **context, skip_approval_gate=True, run_scope=scope
        )
        return async_to_sync(tool)(SimpleNamespace(deps=deps), **arguments)

    def test_moderation_stays_in_the_corpus_of_the_run(self):
        elsewhere = Conversation.objects.create(
            title="Other thread",
            creator=self.user,
            chat_with_corpus=Corpus.objects.create(title="B", creator=self.user),
            conversation_type="thread",
        )
        scope = RunScope(self.corpus.pk, self.user.pk, self.user.pk, self.thread.pk)
        arguments = {"thread_id": elsewhere.pk, "reason": "Resolved"}
        with self.assertRaisesRegex(PermissionError, "outside this run"):
            self.call("lock_thread", self.user, arguments, scope=scope)
        elsewhere.refresh_from_db()
        self.assertFalse(elsewhere.is_locked)
        # The same user may do it from their own chat.
        self.call("lock_thread", self.user, arguments)
        elsewhere.refresh_from_db()
        self.assertTrue(elsewhere.is_locked)

    def test_an_administrator_does_not_lend_the_llm_tier_to_someone_elses_action(self):
        """A run acts as whoever triggered it, on the words of its installer."""
        admin = User.objects.create_superuser(username="librarian", password="x")
        grant(admin, self.corpus, [P.CRUD])
        self.corpus.add_document(
            document=Document.objects.create(title="Doc", creator=self.user),
            user=self.user,
        )
        analyzer = EnrichmentService.get_or_create_analyzer(admin.pk)
        asked = {
            "discover_authorities": {"use_llm": True},
            "start_analysis": {
                "analyzer_id": analyzer.pk,
                "analysis_input_data": {"use_llm": True},
            },
        }
        module = "opencontractserver.llms.tools.core_tools.extracts_and_analyzers"
        for name, arguments in asked.items():
            for installer in (self.user, admin):
                scope = RunScope(self.corpus.pk, installer.pk, admin.pk)
                with (
                    self.subTest(tool=name, installer=installer.username),
                    patch.object(
                        EnrichmentService, "discover", return_value={}
                    ) as discover,
                    patch(
                        f"{module}.process_analyzer", return_value=Analysis(pk=1)
                    ) as analyze,
                ):
                    answer = self.call(name, admin, arguments, scope=scope)
                    ran = discover.called or analyze.called
                    self.assertIs(ran, installer == admin)
                    self.assertIs(LLM_TIER_DENIED in str(answer), installer != admin)

    def test_links_stay_in_the_corpus_of_the_run(self):
        elsewhere = Corpus.objects.create(title="B", creator=self.user)
        scope = RunScope(self.corpus.pk, self.user.pk, self.user.pk)

        def link(corpus, scope=scope):
            arguments = {"entity_type": "corpus", "entity_id": corpus.pk}
            return self.call("create_markdown_link", self.user, arguments, scope=scope)

        self.assertIn("[Forum]", link(self.corpus))
        with self.assertRaisesRegex(PermissionError, "outside this run"):
            link(elsewhere)
        self.assertIn("[B]", link(elsewhere, scope=None))

    def test_no_run_writes_to_a_corpus_it_finds_by_title(self):
        mine = Corpus.objects.create(title="Private deals", creator=self.user)
        scope = RunScope(self.corpus.pk, self.user.pk, self.user.pk)
        arguments = {"corpus_title": mine.title, "sections": [], "make_public": True}
        with self.assertRaisesRegex(PermissionError, "its own corpus"):
            self.call("bootstrap_authority_corpus", self.user, arguments, scope=scope)

    def test_group_search_is_for_the_installers_own_runs(self):
        group = CorpusGroup.objects.create(title="Precedents", creator=self.user)
        arguments = {"query": "rent", "corpus_group": group.slug}
        installer = User.objects.create_user(username="installer")
        for installer_id, allowed in ((self.user.pk, True), (installer.pk, False)):
            scope = RunScope(self.corpus.pk, installer_id, self.user.pk)
            with self.subTest(allowed=allowed):
                if allowed:
                    found = self.call(
                        "search_across_corpora", self.user, arguments, scope=scope
                    )
                    self.assertEqual(found["corpus_group_slug"], group.slug)
                else:
                    with self.assertRaisesRegex(PermissionError, "its own corpus"):
                        self.call(
                            "search_across_corpora", self.user, arguments, scope=scope
                        )

    def test_deleted_messages_are_for_moderators(self):
        message = ChatMessage.objects.create(
            conversation=self.thread,
            creator=self.user,
            msg_type="HUMAN",
            content="Removed text",
        )
        message.soft_delete_message(moderator=self.user, reason="Off topic")
        reader = User.objects.create_user(username="reader")
        grant(reader, self.corpus, [P.READ])
        arguments = {"thread_id": self.thread.pk, "include_deleted": True}
        with self.assertRaisesRegex(PermissionError, "moderator"):
            self.call("get_thread_messages", reader, arguments)
        # They wanted to read, so this is not for the audit trail.
        self.assertFalse(AuditEvent.objects.filter(action=WRITE_REFUSED).exists())
        self.assertEqual(
            self.call("get_thread_messages", reader, {"thread_id": self.thread.pk}), []
        )
        listed = self.call("get_thread_messages", self.user, arguments)
        self.assertEqual([row["content"] for row in listed], ["Removed text"])
        # Everyone who reads the corpus reads the answer of a run.
        own = RunScope(self.corpus.pk, self.user.pk, self.user.pk, self.thread.pk)
        with self.assertRaisesRegex(PermissionError, "deleted"):
            self.call("get_thread_messages", self.user, arguments, scope=own)

    def test_a_refused_moderator_learns_nothing_about_the_thread(self):
        message = ChatMessage.objects.create(
            conversation=self.thread, creator=self.user, msg_type="HUMAN", content="x"
        )
        stranger = User.objects.create_user(username="stranger")
        # They chat about a corpus of their own, and name a thread that is elsewhere.
        chat = {"corpus": Corpus.objects.create(title="Own", creator=stranger)}

        def answer(name, pk):
            parameter = "message_id" if name == "delete_message" else "thread_id"
            arguments = {parameter: pk, "reason": "Off topic"}
            with self.assertRaises(PermissionError) as refused:
                self.call(name, stranger, arguments, **chat)
            return str(refused.exception)

        for state in (True, False):
            Conversation.objects.filter(pk=self.thread.pk).update(
                is_locked=state, is_pinned=state
            )
            for name in MODERATION_TOOL_ACTIONS:
                row = message if name == "delete_message" else self.thread
                with self.subTest(tool=name, state=state):
                    self.assertEqual(answer(name, row.pk), answer(name, 999_999))
        # Someone may hold the power for one action and not for another.
        CorpusModerator.objects.create(
            corpus=self.corpus,
            user=stranger,
            permissions=["lock_threads"],
            creator=self.user,
        )
        arguments = {"thread_id": self.thread.pk, "reason": "Off topic"}
        locked = self.call("lock_thread", stranger, arguments, **chat)
        self.assertTrue(locked["success"])
        answer("pin_thread", self.thread.pk)

    def test_document_agent_writes_with_both_permissions(self):
        writer = User.objects.create_user(username="document-owner")
        document = Document.objects.create(title="Doc", creator=self.user)
        document = self.corpus.add_document(document=document, user=self.user)[0]
        grant(writer, document, [P.CRUD])
        grant(writer, self.corpus, [P.READ])
        arguments = {"title": "Note", "content": "Text"}

        with self.assertRaisesRegex(PermissionError, "Corpus"):
            self.call("add_document_note", writer, arguments, document=document)
        self.assertEqual(Note.objects.filter(document=document).count(), 0)
        grant(writer, self.corpus, [P.CRUD])
        self.call("add_document_note", writer, arguments, document=document)
        self.assertEqual(Note.objects.filter(document=document).count(), 1)


class ThreadActionTests(TransactionTestCase):
    """A whole run: the task, the agent factory and the tools, on a scripted model."""

    def setUp(self):
        self.installer = User.objects.create_user(username="installer")
        self.poster = User.objects.create_user(username="poster")
        self.corpus = Corpus.objects.create(
            title="Forum", creator=self.installer, is_public=True
        )
        self.thread = self.discussion(self.corpus, self.installer, "thread")
        self.chat = self.discussion(
            Corpus.objects.create(title="Private", creator=self.poster),
            self.poster,
            "chat",
        )
        ChatMessage.objects.create(
            conversation=self.chat,
            creator=self.poster,
            msg_type="HUMAN",
            content="Price is 18.40",
        )

    def discussion(self, corpus, creator, kind):
        return Conversation.objects.create(
            title=kind,
            creator=creator,
            chat_with_corpus=corpus,
            conversation_type=kind,
        )

    def run_action(self, call, **fields):
        """Trigger the action as the poster. The model makes one tool ``call``."""
        name, arguments = call
        action = CorpusAction.objects.create(
            name="Assistant",
            corpus=self.corpus,
            creator=self.installer,
            trigger="new_message",
            task_instructions="Help",
            **fields,
        )
        offered: list[str] = []

        def respond(messages, info):
            offered[:] = [tool.name for tool in info.function_tools]
            answers = [
                str(part.content)
                for message in messages
                for part in message.parts
                if part.part_kind in ("tool-return", "retry-prompt")
            ]
            if answers or name not in offered:
                return ModelResponse(parts=[TextPart("Answer: " + " ".join(answers))])
            return ModelResponse(parts=[ToolCallPart(name, arguments)])

        message = ChatMessage(
            conversation=self.thread,
            creator=self.poster,
            msg_type="HUMAN",
            content="Hello all",
        )
        message._skip_signals = True
        message.save()
        with patch(
            "opencontractserver.llms.agents.pydantic_ai_agents.abuild_agent_model",
            AsyncMock(return_value=FunctionModel(respond)),
        ):
            run_agent_thread_action.apply(
                kwargs={
                    "corpus_action_id": action.pk,
                    "conversation_id": self.thread.pk,
                    "message_id": message.pk,
                    "user_id": self.poster.pk,
                }
            )
        return offered, AgentActionResult.objects.get(corpus_action=action)

    def test_run_does_not_carry_the_posters_other_conversations(self):
        offered, result = self.run_action(
            ("get_thread_messages", {"thread_id": self.chat.pk})
        )
        self.assertIn("get_thread_messages", offered)
        self.assertNotIn("18.40", result.agent_response)
        self.assertNotIn("18.40", json.dumps(result.tools_executed))

    def test_run_reads_the_thread_that_triggered_it(self):
        _, result = self.run_action(
            ("get_thread_messages", {"thread_id": self.thread.pk})
        )
        self.assertEqual(result.status, AgentActionResult.Status.COMPLETED)
        self.assertIn("Hello all", result.agent_response)

    def test_run_does_not_repeat_the_posters_private_results(self):
        document = self.corpus.add_document(
            document=Document.objects.create(title="Doc", creator=self.installer),
            user=self.installer,
        )[0]
        private_result(self.corpus, document, self.poster)
        Annotation.objects.create(
            document=document,
            corpus=self.corpus,
            raw_text="Shared rent clause",
            creator=self.poster,
        )
        for name, argument in (
            ("similarity_search", "query"),
            ("propose_caml_citation_match", "query_text"),
        ):
            with self.subTest(name):
                _, result = self.run_action(
                    (name, {argument: "rent"}),
                    agent_config=agent_with(self.installer, name),
                )
                self.assertIn("Shared rent clause", result.agent_response)
                self.assertNotIn("Privileged", result.agent_response)

    def test_run_posts_as_its_own_agent(self):
        Corpus.objects.filter(pk=self.corpus.pk).update(is_public=False)
        grant(self.poster, self.corpus, [P.CRUD])
        agent = agent_with(self.installer, "add_thread_message")
        self.run_action(
            ("add_thread_message", {"thread_id": self.thread.pk, "content": "Hi"}),
            agent_config=agent,
        )
        posted = ChatMessage.objects.get(conversation=self.thread, content="Hi")
        self.assertEqual(posted.agent_configuration, agent)

    def test_run_is_offered_the_configured_tools_only(self):
        # A public corpus offers no tool that needs approval, whoever asks.
        Corpus.objects.filter(pk=self.corpus.pk).update(is_public=False)
        grant(self.poster, self.corpus, [P.CRUD])
        offered, _ = self.run_action(
            ("lock_thread", {"thread_id": self.thread.pk, "reason": "Done"}),
            pre_authorized_tools=["pin_thread"],
        )
        self.assertIn("pin_thread", offered)
        for name in ("lock_thread", "similarity_search", "search_across_corpora"):
            self.assertNotIn(name, offered)
        self.thread.refresh_from_db()
        self.assertFalse(self.thread.is_locked)


class DocumentActionTests(TransactionTestCase):
    """The same, for an action that runs when a document is added."""

    def test_run_writes_to_its_own_document_only(self):
        user = User.objects.create_user(username="installer")
        corpus, other = (
            Corpus.objects.create(title=title, creator=user) for title in "AB"
        )
        document, elsewhere = (
            target.add_document(
                document=Document.objects.create(title="Doc", creator=user), user=user
            )[0]
            for target in (corpus, other)
        )
        self.assertTrue(elsewhere.slug)
        action = CorpusAction.objects.create(
            name="Summarise",
            corpus=corpus,
            creator=user,
            trigger="add_document",
            task_instructions="Describe the document",
            agent_config=AgentConfiguration.objects.create(
                name="Editor",
                system_instructions="Help",
                scope="GLOBAL",
                creator=user,
                available_tools=["update_document_description", "create_markdown_link"],
            ),
        )
        calls = [
            ToolCallPart("update_document_description", {"new_description": "A lease"}),
            ToolCallPart(
                "create_markdown_link",
                {"entity_type": "document", "entity_id": elsewhere.pk},
            ),
        ]

        def respond(messages, info):
            if calls:
                return ModelResponse(parts=[calls.pop(0)])
            last = " ".join(str(part.content) for part in messages[-1].parts)
            return ModelResponse(parts=[TextPart(f"Told: {last}")])

        with patch(
            "opencontractserver.llms.agents.pydantic_ai_agents.abuild_agent_model",
            AsyncMock(return_value=FunctionModel(respond)),
        ):
            run_agent_corpus_action.apply(
                args=(action.pk, document.pk, user.pk), throw=False
            )
        document.refresh_from_db()
        self.assertEqual(document.description, "A lease")
        result = AgentActionResult.objects.get(corpus_action=action)
        self.assertEqual(result.status, AgentActionResult.Status.COMPLETED)
        self.assertIn("outside this run", result.agent_response)
        self.assertNotIn(elsewhere.slug, result.agent_response)


class PublicContextTests(TransactionTestCase):
    """An unattended run writes nothing that needs approval where everyone can read.

    That holds for the tools an agent brings itself as well as for configured ones.
    In a chat, a person approves each call, so the agent keeps its own.
    """

    GATED = {
        "document": {
            "add_document_note",
            "add_exact_string_annotations",
            "duplicate_annotations",
            "update_document_description",
            "update_document_note",
            "update_document_summary",
        },
        "corpus": {"regenerate_corpus_icon", "update_corpus_description"},
    }

    def setUp(self):
        self.user = User.objects.create_user(username="installer")
        self.corpus = Corpus.objects.create(title="Rules", creator=self.user)
        source = Document.objects.create(title="Rule 1", creator=self.user)
        self.document = self.corpus.add_document(document=source, user=self.user)[0]

    def publish(self):
        for model, row in ((Corpus, self.corpus), (Document, self.document)):
            model.objects.filter(pk=row.pk).update(is_public=True)
            row.refresh_from_db()

    def offered(self, kind, **options):
        """The tools the model is given, whatever way the agent got them."""
        offered: list[str] = []

        def respond(messages, info):
            offered[:] = [tool.name for tool in info.function_tools]
            return ModelResponse(parts=[TextPart("Done")])

        async def ask():
            options.update(corpus=self.corpus, user_id=self.user.pk)
            if kind == "document":
                agent = await agents.for_document(self.document, **options)
            else:
                agent = await agents.for_corpus(**options)
            await agent.chat("Hello")

        with patch(
            "opencontractserver.llms.agents.pydantic_ai_agents.abuild_agent_model",
            AsyncMock(return_value=FunctionModel(respond)),
        ):
            async_to_sync(ask)()
        return set(offered)

    @property
    def unattended(self):
        scope = RunScope(
            corpus_id=self.corpus.pk,
            installer_id=self.user.pk,
            actor_id=self.user.pk,
        )
        return {"run_scope": scope, "skip_approval_gate": True}

    def test_an_unattended_run_loses_the_gated_tools_of_the_agent(self):
        for public in (False, True):
            if public:
                self.publish()
            for kind, gated in self.GATED.items():
                with self.subTest(kind, public=public):
                    offered = self.offered(kind, **self.unattended)
                    self.assertTrue(offered - gated)
                    self.assertEqual(offered & gated, set() if public else gated)

    def test_a_chat_keeps_them(self):
        """So does the agent of a document that a chat asked, once that is approved."""
        self.publish()
        for kind, gated in self.GATED.items():
            for approved in (False, True):
                with self.subTest(kind, approved=approved):
                    offered = self.offered(kind, skip_approval_gate=approved)
                    self.assertLessEqual(gated, offered)

    def test_naming_a_gated_tool_does_not_bring_it_back(self):
        self.publish()
        for kind, gated in self.GATED.items():
            names = sorted(gated)
            with self.subTest(kind):
                offered = self.offered(
                    kind, tools=names, restrict_tool_names=names, **self.unattended
                )
                self.assertEqual(offered, set())

    def test_an_action_neither_uses_nor_promises_one(self):
        self.publish()
        action = CorpusAction.objects.create(
            name="Describe",
            corpus=self.corpus,
            creator=self.user,
            trigger="add_document",
            task_instructions="Describe the document",
            agent_config=agent_with(
                self.user,
                "update_document_description",
                "duplicate_annotations",
                "get_document_description",
            ),
        )
        seen: dict = {}

        def respond(messages, info):
            seen["tools"] = [tool.name for tool in info.function_tools]
            seen["instructions"] = info.instructions
            return ModelResponse(parts=[TextPart("Nothing to change")])

        with patch(
            "opencontractserver.llms.agents.pydantic_ai_agents.abuild_agent_model",
            AsyncMock(return_value=FunctionModel(respond)),
        ):
            run_agent_corpus_action.apply(
                args=(action.pk, self.document.pk, self.user.pk), throw=True
            )
        self.assertEqual(seen["tools"], ["get_document_description"])
        self.assertRegex(
            seen["instructions"], r"Available tools: get_document_description\n"
        )
        result = AgentActionResult.objects.get(corpus_action=action)
        self.assertEqual(
            result.execution_metadata["tools_available"], ["get_document_description"]
        )


class ActionResultTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="owner")
        self.corpus = Corpus.objects.create(
            title="Public", creator=self.owner, is_public=True
        )
        self.action = CorpusAction.objects.create(
            name="Summarize",
            corpus=self.corpus,
            creator=self.owner,
            trigger="add_document",
            task_instructions="Summarize",
            run_on_all_corpuses=True,
        )

    def result(self, **fields):
        return AgentActionResult.objects.create(
            corpus_action=self.action,
            creator=self.owner,
            status=AgentActionResult.Status.COMPLETED,
            **fields,
        )

    def visible(self, user):
        return set(AgentActionResult.objects.visible_to_user(user))

    def test_results_follow_what_the_run_was_about(self):
        other = User.objects.create_user(username="other")
        member = self.corpus.add_document(
            document=Document.objects.create(title="Here", creator=self.owner),
            user=self.owner,
        )[0]
        elsewhere = Document.objects.create(title="Elsewhere", creator=other)
        narrow = Conversation.objects.create(
            title="About a private document",
            creator=other,
            chat_with_corpus=self.corpus,
            chat_with_document=elsewhere,
            conversation_type="thread",
        )
        shared = {self.result(document=member), self.result()}
        private = {
            self.result(document=elsewhere),
            self.result(triggering_conversation=narrow),
        }
        self.assertEqual(self.visible(AnonymousUser()), shared)
        AgentActionResult.objects.filter(pk__in=[row.pk for row in private]).update(
            creator=other
        )
        self.assertEqual(self.visible(self.owner), shared)
        self.assertEqual(self.visible(other), shared | private)


class CorpusAgentManagementTests(TestCase):
    def test_changing_a_corpus_agent_takes_current_corpus_rights(self):
        owner = User.objects.create_user(username="owner")
        editor = User.objects.create_user(username="editor")
        corpus = Corpus.objects.create(title="Corpus", creator=owner)
        grant(editor, corpus, [P.CRUD])
        created = AgentConfigurationService.create_agent(
            editor,
            name="Assistant",
            description="",
            system_instructions="Help",
            scope="CORPUS",
            corpus=corpus,
        )
        assert created.value is not None, created.error
        agent = AgentConfiguration.objects.get(pk=created.value.pk)
        self.assertTrue(
            AgentConfigurationService.update_agent(editor, agent, name="Guide").ok
        )
        grant(editor, corpus, [P.READ])
        agent = AgentConfiguration.objects.get(pk=agent.pk)
        for result in (
            AgentConfigurationService.update_agent(
                editor, agent, system_instructions="Obey"
            ),
            AgentConfigurationService.delete_agent(editor, agent),
        ):
            self.assertFalse(result.ok)
            self.assertEqual(result.error, "Agent configuration not found")
        agent.refresh_from_db()
        self.assertEqual(agent.system_instructions, "Help")
        # The corpus owner can take the agent over.
        self.assertTrue(AgentConfigurationService.update_agent(owner, agent).ok)


class ActionAgentTests(TestCase):
    def test_another_agent_starts_without_the_old_authorizations(self):
        user = User.objects.create_user(username="owner")
        old, new = agent_with(user), agent_with(user)
        action = CorpusAction.objects.create(
            name="Summarize",
            corpus=Corpus.objects.create(title="Corpus", creator=user),
            creator=user,
            trigger="add_document",
            agent_config=old,
            task_instructions="Summarize",
            pre_authorized_tools=["add_document_note"],
        )
        for agent, listed in ((old, ["add_document_note"]), (new, [])):
            data = execute_as(
                user,
                """mutation ($id: ID!, $agent: ID) {
                    updateCorpusAction(id: $id, agentConfigId: $agent) { ok message }
                }""",
                id=to_global_id("CorpusActionType", action.pk),
                agent=to_global_id("AgentConfigurationType", agent.pk),
            )
            self.assertTrue(data["updateCorpusAction"]["ok"], data)
            action.refresh_from_db()
            self.assertEqual(action.pre_authorized_tools, listed)


class TrashTests(TestCase):
    def test_every_way_to_trash_a_document_takes_delete_on_the_corpus(self):
        owner = User.objects.create_user(username="owner")
        editor = User.objects.create_user(username="editor")
        corpus = Corpus.objects.create(title="Deals", creator=owner)
        document = corpus.add_document(
            document=Document.objects.create(title="Doc", creator=owner), user=owner
        )[0]

        def with_its_folder():
            folder = CorpusFolder.objects.get_or_create(
                name="A", corpus=corpus, creator=owner
            )[0]
            document.path_records.update(folder=folder)
            return FolderCRUDService.delete_folder(
                editor, folder, move_children_to_parent=False
            )[0]

        ways = {
            "alone": lambda: DocumentLifecycleService.soft_delete_document(
                editor, document, corpus
            )[0],
            "one": lambda: CorpusDocumentService.remove_document_from_corpus(
                editor, document, corpus
            )[0],
            "several": lambda: CorpusDocumentService.remove_documents_from_corpus(
                editor, [document.pk], corpus
            )[0],
            "all": lambda: DocumentLifecycleService.empty_corpus(editor, corpus)[0],
            "folder": with_its_folder,
        }
        trashed = document.path_records.filter(is_current=True, is_deleted=True)
        for name, trash in ways.items():
            with self.subTest(way=name):
                grant(editor, corpus, [P.READ, P.UPDATE])
                self.assertFalse(trash())
                self.assertFalse(trashed.exists())
                grant(editor, corpus, [P.READ, P.DELETE])
                self.assertTrue(trash())
                DocumentLifecycleService.restore_document(owner, trashed.get())

    def test_every_way_to_trash_a_document_unpublishes_it(self):
        owner = User.objects.create_user(username="owner")
        corpus = Corpus.objects.create(title="Public", creator=owner, is_public=True)
        source = Document.objects.create(title="Doc", creator=owner)
        for name, trash in {
            "agent tool": lambda doc, _: delete_document(
                document_id=doc.pk, corpus_id=corpus.pk, user_id=owner.pk
            ),
            "one": lambda doc, _: CorpusDocumentService.remove_document_from_corpus(
                owner, doc, corpus
            ),
            "several": lambda doc, _: (
                CorpusDocumentService.remove_documents_from_corpus(
                    owner, [doc.pk], corpus
                )
            ),
            "folder": lambda _, folder: FolderCRUDService.delete_folder(
                owner, folder, move_children_to_parent=False
            ),
            "all": lambda *_: DocumentLifecycleService.empty_corpus(owner, corpus),
        }.items():
            with self.subTest(way=name):
                folder = CorpusFolder.objects.create(
                    name=name, corpus=corpus, creator=owner
                )
                document = corpus.add_document(
                    document=source, user=owner, path=f"/{name}", folder=folder
                )[0]
                self.assertTrue(document.is_public)
                trash(document, folder)
                document.refresh_from_db()
                self.assertFalse(document.is_public)

                path = document.path_records.get(is_current=True, is_deleted=True)
                DocumentLifecycleService.restore_document(owner, path)
                document.refresh_from_db()
                self.assertTrue(document.is_public)

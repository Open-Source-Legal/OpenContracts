from __future__ import annotations

"""Tests for nested approval gates (corpus → document sub-agent propagation).

These tests verify:
1. Sub-agent approval events propagate through ask_document_tool to the corpus
   agent level as ToolConfirmationRequired exceptions.
2. Metadata (_sub_tool_name / _sub_tool_arguments) is preserved for the UI
   and stripped before tool execution.
3. config._approved_metadata is set only during post-approval tool execution
   and cannot be manipulated by the LLM.
4. Malformed approval events are handled gracefully.
5. One approval carries out the one call that the person saw.

Uses TransactionTestCase and @pytest.mark.serial because async Django ORM
calls require fresh database connections that do not work well with
TestCase's transaction-based isolation.
"""

import asyncio
import inspect
import json
import types
from dataclasses import dataclass, field
from typing import Any, Literal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import TransactionTestCase, override_settings
from pydantic_ai.messages import (
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from opencontractserver.annotations.models import Note
from opencontractserver.constants.context_guardrails import FINISHED_CALL_MAX_CHARS
from opencontractserver.constants.conversations import (
    APPROVED_TEXT,
    AWAITING_APPROVAL_TEXT,
)
from opencontractserver.conversations.models import ChatMessage, Conversation
from opencontractserver.corpuses.models import Corpus, CorpusGroup
from opencontractserver.documents.models import Document
from opencontractserver.llms import agents
from opencontractserver.llms.agents.core_agents import (
    ApprovalNeededEvent,
    ApprovalResultEvent,
    ErrorEvent,
    FinalEvent,
    MessageState,
    SourceEvent,
    UnifiedStreamEvent,
)
from opencontractserver.llms.agents.pydantic_ai_agents import PydanticAIDocumentAgent
from opencontractserver.llms.exceptions import ToolConfirmationRequired
from opencontractserver.llms.tools.tool_factory import CoreTool
from opencontractserver.llms.tools.tool_registry import TOOLS_REQUIRING_APPROVAL
from opencontractserver.shared.audit_actor import acting_as
from opencontractserver.shared.refusals import Refusals
from opencontractserver.shared.services.authorization.corpus_actions import RunScope
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

User = get_user_model()

# The closure inside PydanticAICorpusAgent.create() imports _agents_api as:
#     from opencontractserver.llms import agents as _agents_api
# This resolves to the AgentAPI singleton at opencontractserver.llms.api.agents.
# To intercept ask_document_tool's calls to _agents_api.for_document(), we
# must patch AgentAPI.for_document on that instance — NOT a module-level name.
_AGENTS_API_FOR_DOC_PATCH = "opencontractserver.llms.api.AgentAPI.for_document"


# ---------------------------------------------------------------------------
# Helpers – lightweight stubs for PydanticAI internals
# ---------------------------------------------------------------------------


@dataclass
class _FakeApprovalEvent:
    """Mimics the UnifiedStreamEvent emitted by a sub-agent when a tool
    requires approval."""

    type: Literal["approval_needed"] = "approval_needed"
    pending_tool_call: dict[str, Any] = field(default_factory=dict)


@dataclass
class _FakeContentEvent:
    type: Literal["content"] = "content"
    content: str = "Some document content."


@dataclass
class _FakeFinalEvent:
    type: Literal["final"] = "final"
    content: str = "Done."
    sources: list = field(default_factory=list)
    metadata: dict = field(default_factory=dict)


class _IterCtx:
    """Async context manager mimicking a successful agent.iter() call."""

    async def __aenter__(self):
        return types.SimpleNamespace(
            output="ok",
            usage=lambda: None,
            result=types.SimpleNamespace(output="ok", usage=lambda: None),
        )

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _fake_function_toolset(entries: dict[str, Any]) -> Any:
    """Return a MagicMock that satisfies isinstance(_, FunctionToolset) and
    exposes a .tools dict, mimicking the public toolset surface that
    pydantic-ai exposes via Agent.toolsets.
    """
    from pydantic_ai.toolsets import FunctionToolset

    ts = MagicMock(spec=FunctionToolset)
    ts.tools = entries
    return ts


# ---------------------------------------------------------------------------
# Mock sub-agent that yields configurable stream events
# ---------------------------------------------------------------------------


class _MockSubAgent:
    """A mock document agent whose stream() yields configurable events."""

    def __init__(self, events: list):
        self._events = events

    async def stream(self, question: str):
        for ev in self._events:
            yield ev


def _extract_tool(tools_list, name: str):
    """Find a tool callable by __name__ from a list of tool callables."""
    for t in tools_list or []:
        if getattr(t, "__name__", None) == name:
            return t
    return None


# ---------------------------------------------------------------------------
# Test suite
# ---------------------------------------------------------------------------


@pytest.mark.serial
class TestNestedApprovalGates(TransactionTestCase):
    """Tests for nested sub-agent approval propagation.

    Uses TransactionTestCase because async test methods with Django ORM calls
    don't work well with TestCase's transaction-based isolation.
    """

    def setUp(self):
        super().setUp()
        self.user: User = User.objects.create_user("nested-approval-user")
        self.corpus: Corpus = Corpus.objects.create(
            title="Nested Test Corpus",
            description="",
            creator=self.user,
            is_public=False,
        )
        self.document: Document = Document.objects.create(
            title="Nested Test Doc",
            description="",
            creator=self.user,
            is_public=False,
        )
        self.document, _, _ = self.corpus.add_document(
            document=self.document, user=self.user
        )

    # ------------------------------------------------------------------
    # Utilities
    # ------------------------------------------------------------------

    async def _create_corpus_agent(self, sub_agent_events=None):
        """Create a corpus agent with mocked PydanticAIAgent.

        The PydanticAIAgent constructor is mocked so no real LLM is needed.
        The mock captures ``tools=`` passed to the constructor, which lets
        tests retrieve corpus-specific closures (ask_document, etc.) that
        are NOT stored on ``config.tools``.
        """
        from opencontractserver.llms.agents.agent_factory import (
            UnifiedAgentFactory,
        )
        from opencontractserver.llms.types import AgentFramework

        # Default sub-agent events: yield an approval_needed event
        if sub_agent_events is None:
            sub_agent_events = [
                _FakeApprovalEvent(
                    pending_tool_call={
                        "name": "update_document_summary",
                        "arguments": {"new_content": "test summary"},
                        "tool_call_id": "sub-tc-1",
                    },
                ),
            ]

        mock_sub_agent = _MockSubAgent(sub_agent_events)

        with patch(
            "opencontractserver.llms.agents.pydantic_ai_factory.PydanticAIAgent"
        ) as mock_agent_cls:
            inst = MagicMock()
            inst.iter = MagicMock(return_value=_IterCtx())
            inst.toolsets = []
            inst.run = AsyncMock(
                return_value=types.SimpleNamespace(
                    data="ok", sources=[], usage=lambda: None
                )
            )
            mock_agent_cls.return_value = inst

            agent = await UnifiedAgentFactory.create_corpus_agent(
                corpus=self.corpus.id,
                framework=AgentFramework.PYDANTIC_AI,
                user_id=self.user.id,
            )

            # Capture the tools that were passed to PydanticAIAgent(tools=...)
            # These are the corpus-specific closures built inside create().
            call_kwargs = mock_agent_cls.call_args
            effective_tools = (
                call_kwargs.kwargs.get("tools")
                or (call_kwargs.args[1] if len(call_kwargs.args) > 1 else [])
                or []
            )

        agent._effective_tools = effective_tools
        agent._mock_sub_agent = mock_sub_agent
        return agent

    async def _collect(self, gen):
        items: list[UnifiedStreamEvent] = []
        async for ev in gen:
            items.append(ev)
        return items

    def _get_ask_doc(self, agent):
        """Retrieve the ask_document tool callable from the agent."""
        fn = _extract_tool(agent._effective_tools, "ask_document")
        self.assertIsNotNone(fn, "ask_document tool not found in effective_tools")
        return fn

    _CTX_DOCUMENT_ID_DEFAULT = object()

    def _make_ctx(
        self, *, skip_approval_gate: bool = False, document_id=_CTX_DOCUMENT_ID_DEFAULT
    ):
        """Build a lightweight tool-call context stub for ask_document tests.

        ``document_id`` defaults to ``self.document`` (a document-scoped
        agent). Pass ``document_id=None`` explicitly for a corpus-level agent
        context not bound to a single document — the shape a real corpus
        agent has when resolving ``ask_document`` calls dynamically, and the
        only shape ``_validate_resource_id_params`` lets a foreign
        ``document_id`` argument through without tripping its context-mismatch
        guard.
        """
        resolved_document_id = (
            self.document.id
            if document_id is self._CTX_DOCUMENT_ID_DEFAULT
            else document_id
        )

        class _Ctx:
            tool_call_id = "test-call"
            deps = types.SimpleNamespace(
                skip_approval_gate=skip_approval_gate,
                user_id=self.user.id,
                document_id=resolved_document_id,
                corpus_id=self.corpus.id,
            )

        return _Ctx()

    # ------------------------------------------------------------------
    # Tests: ask_document_tool approval propagation
    # ------------------------------------------------------------------

    async def test_ask_document_tool_propagates_approval(self):
        """ask_document_tool should raise ToolConfirmationRequired when
        a sub-agent emits an approval_needed event."""
        agent = await self._create_corpus_agent()
        ask_doc_fn = self._get_ask_doc(agent)

        with patch(
            _AGENTS_API_FOR_DOC_PATCH,
            new_callable=AsyncMock,
            return_value=agent._mock_sub_agent,
        ):
            ctx = self._make_ctx()

            with self.assertRaises(ToolConfirmationRequired) as cm:
                await ask_doc_fn(
                    ctx,
                    document_id=self.document.id,
                    question="What is this document about?",
                )

            exc = cm.exception
            self.assertEqual(exc.tool_name, "ask_document")
            self.assertEqual(exc.tool_args["document_id"], self.document.id)
            self.assertEqual(exc.tool_args["question"], "What is this document about?")
            self.assertEqual(exc.tool_args["_sub_tool_name"], "update_document_summary")
            self.assertEqual(
                exc.tool_args["_sub_tool_arguments"],
                {"new_content": "test summary"},
            )
            self.assertEqual(exc.tool_call_id, "sub-tc-1")

    async def test_ask_document_tool_normal_flow_without_approval(self):
        """When sub-agent completes without approval events, the tool should
        return normally."""
        normal_events = [
            _FakeContentEvent(content="The document is about testing."),
            _FakeFinalEvent(content="Done.", sources=[], metadata={}),
        ]
        agent = await self._create_corpus_agent(sub_agent_events=normal_events)
        ask_doc_fn = self._get_ask_doc(agent)

        with patch(
            _AGENTS_API_FOR_DOC_PATCH,
            new_callable=AsyncMock,
            return_value=agent._mock_sub_agent,
        ):
            ctx = self._make_ctx()

            result = await ask_doc_fn(
                ctx,
                document_id=self.document.id,
                question="What is this document about?",
            )

            self.assertIn("answer", result)
            self.assertEqual(result["answer"], "The document is about testing.")

    @override_settings(AUDIT_OPENS=True)
    async def test_ask_document_opens_the_document(self):
        """The audit trail has it, whichever tools the sub-agent then uses."""
        agent = await self._create_corpus_agent(sub_agent_events=[_FakeFinalEvent()])
        collected = Refusals()
        with (
            patch(
                _AGENTS_API_FOR_DOC_PATCH,
                new_callable=AsyncMock,
                return_value=agent._mock_sub_agent,
            ),
            acting_as(self.user),
            collected.collecting(),
        ):
            await self._get_ask_doc(agent)(
                self._make_ctx(document_id=None),
                document_id=self.document.id,
                question="What is it?",
            )
        opened = {
            (each.model, each.pk, each.via)
            for each in collected.openings.by_key.values()
        }
        self.assertIn((Document, self.document.id, "agent ask_document"), opened)

    def _create_cross_corpus_group_fixtures(self):
        """Sync ORM setup for the cross-corpus-group test (run off-thread)."""
        foreign_corpus = Corpus.objects.create(
            title="Group Member Corpus",
            description="",
            creator=self.user,
            is_public=False,
        )
        foreign_document = Document.objects.create(
            title="Group Member Document",
            description="",
            creator=self.user,
            is_public=False,
        )
        foreign_document, _, _ = foreign_corpus.add_document(
            document=foreign_document, user=self.user
        )
        group = CorpusGroup.objects.create(
            title="Nested Group", creator=self.user, is_public=False
        )
        group.corpora.set([self.corpus, foreign_corpus])
        return foreign_corpus, foreign_document, group

    async def test_ask_document_tool_resolves_cross_corpus_group_member(self):
        """A group-qualified cross-corpus result keeps the group permission gate."""
        foreign_corpus, foreign_document, group = await sync_to_async(
            self._create_cross_corpus_group_fixtures
        )()

        normal_events = [
            _FakeContentEvent(content="Cross-corpus document answer."),
            _FakeFinalEvent(content="Done.", sources=[], metadata={}),
        ]
        agent = await self._create_corpus_agent(sub_agent_events=normal_events)
        ask_doc_fn = self._get_ask_doc(agent)

        with patch(
            _AGENTS_API_FOR_DOC_PATCH,
            new_callable=AsyncMock,
            return_value=agent._mock_sub_agent,
        ) as for_document:
            # A corpus-level agent isn't bound to a single document, unlike
            # every other test in this class — that's the shape being tested
            # here, so the context must not be either (see _make_ctx).
            result = await ask_doc_fn(
                self._make_ctx(document_id=None),
                document_id=foreign_document.id,
                question="What does this group document say?",
                corpus_group=group.slug,
            )

        self.assertEqual(result["answer"], "Cross-corpus document answer.")
        self.assertEqual(
            for_document.await_args.kwargs["document"], foreign_document.id
        )
        self.assertEqual(for_document.await_args.kwargs["corpus"], foreign_corpus.id)

    # ------------------------------------------------------------------
    # Tests: malformed approval events
    # ------------------------------------------------------------------

    async def test_malformed_approval_event_missing_name(self):
        """An approval_needed event with missing 'name' in pending_tool_call
        should be skipped gracefully."""
        events = [
            _FakeApprovalEvent(
                pending_tool_call={
                    "arguments": {"x": 1},
                    "tool_call_id": "tc-bad",
                },
            ),
            _FakeContentEvent(content="Continuing after bad event."),
            _FakeFinalEvent(content="Done.", sources=[], metadata={}),
        ]
        agent = await self._create_corpus_agent(sub_agent_events=events)
        ask_doc_fn = self._get_ask_doc(agent)

        with patch(
            _AGENTS_API_FOR_DOC_PATCH,
            new_callable=AsyncMock,
            return_value=agent._mock_sub_agent,
        ):
            ctx = self._make_ctx()

            result = await ask_doc_fn(
                ctx,
                document_id=self.document.id,
                question="Test",
            )
            self.assertIn("answer", result)
            self.assertEqual(result["answer"], "Continuing after bad event.")

    async def test_malformed_approval_event_empty_name(self):
        """An approval event with empty string name should be skipped."""
        events = [
            _FakeApprovalEvent(
                pending_tool_call={
                    "name": "",
                    "arguments": {},
                    "tool_call_id": "tc-empty",
                },
            ),
            _FakeContentEvent(content="After empty name event."),
            _FakeFinalEvent(content="Done.", sources=[], metadata={}),
        ]
        agent = await self._create_corpus_agent(sub_agent_events=events)
        ask_doc_fn = self._get_ask_doc(agent)

        with patch(
            _AGENTS_API_FOR_DOC_PATCH,
            new_callable=AsyncMock,
            return_value=agent._mock_sub_agent,
        ):
            ctx = self._make_ctx()

            result = await ask_doc_fn(
                ctx,
                document_id=self.document.id,
                question="Test",
            )
            self.assertEqual(result["answer"], "After empty name event.")

    async def test_malformed_approval_event_non_dict(self):
        """An approval event with non-dict pending_tool_call should be skipped."""
        events = [
            _FakeApprovalEvent(pending_tool_call="not-a-dict"),
            _FakeContentEvent(content="After non-dict event."),
            _FakeFinalEvent(content="Done.", sources=[], metadata={}),
        ]
        agent = await self._create_corpus_agent(sub_agent_events=events)
        ask_doc_fn = self._get_ask_doc(agent)

        with patch(
            _AGENTS_API_FOR_DOC_PATCH,
            new_callable=AsyncMock,
            return_value=agent._mock_sub_agent,
        ):
            ctx = self._make_ctx()

            result = await ask_doc_fn(
                ctx,
                document_id=self.document.id,
                question="Test",
            )
            self.assertEqual(result["answer"], "After non-dict event.")

    # ------------------------------------------------------------------
    # Tests: metadata stripping in resume_with_approval
    # ------------------------------------------------------------------

    async def test_metadata_keys_stripped_before_tool_execution(self):
        """_-prefixed keys in tool_args should be stripped before the tool
        function is called in resume_with_approval."""
        from opencontractserver.conversations.models import ChatMessage, Conversation
        from opencontractserver.llms.agents.agent_factory import (
            UnifiedAgentFactory,
        )
        from opencontractserver.llms.types import AgentFramework

        # Capture the args that the tool receives
        captured_args = {}

        async def _spy_tool(ctx, **kwargs):
            captured_args.update(kwargs)
            return {"result": "success"}

        with patch(
            "opencontractserver.llms.agents.pydantic_ai_factory.PydanticAIAgent"
        ) as mock_agent_cls:
            inst = MagicMock()
            inst.run = AsyncMock(
                return_value=types.SimpleNamespace(
                    data="ok", sources=[], usage=lambda: None
                )
            )
            inst.iter = MagicMock(return_value=_IterCtx())
            # resume_with_approval falls back to pydantic-ai's public
            # function-toolset registry (Agent.toolsets) to find the tool
            # callable when config.tools doesn't carry it.
            inst.toolsets = [
                _fake_function_toolset(
                    {"ask_document": types.SimpleNamespace(function=_spy_tool)}
                )
            ]
            mock_agent_cls.return_value = inst

            agent = await UnifiedAgentFactory.create_corpus_agent(
                corpus=self.corpus.id,
                framework=AgentFramework.PYDANTIC_AI,
                user_id=self.user.id,
            )

        conversation = await Conversation.objects.acreate(
            creator=self.user,
            conversation_type="chat",
        )
        agent.conversation_manager.conversation = conversation

        paused_msg = await ChatMessage.objects.acreate(
            conversation=conversation,
            content="Awaiting approval",
            msg_type="LLM",
            creator=self.user,
            data={
                "state": str(MessageState.AWAITING_APPROVAL),
                "pending_tool_call": {
                    "name": "ask_document",
                    "arguments": {
                        "document_id": self.document.id,
                        "question": "test question",
                        "_sub_tool_name": "update_document_summary",
                        "_sub_tool_arguments": {"new_content": "test"},
                    },
                    "tool_call_id": "call-nested-1",
                },
            },
        )

        events = []
        async for ev in agent.resume_with_approval(paused_msg.id, approved=True):
            events.append(ev)

        # Verify that _-prefixed keys were NOT passed to the tool
        self.assertNotIn("_sub_tool_name", captured_args)
        self.assertNotIn("_sub_tool_arguments", captured_args)
        # But the actual args should be present
        self.assertIn("document_id", captured_args)
        self.assertIn("question", captured_args)

    # ------------------------------------------------------------------
    # Tests: config._approved_metadata lifecycle
    # ------------------------------------------------------------------

    async def test_approved_metadata_set_during_resume_and_reset_after(self):
        """config._approved_metadata should hold the ``_``-prefixed arguments during
        tool execution in resume_with_approval and be empty afterwards."""
        from opencontractserver.conversations.models import ChatMessage, Conversation
        from opencontractserver.llms.agents.agent_factory import (
            UnifiedAgentFactory,
        )
        from opencontractserver.llms.types import AgentFramework

        metadata_during_execution = []

        with patch(
            "opencontractserver.llms.agents.pydantic_ai_factory.PydanticAIAgent"
        ) as mock_agent_cls:
            inst = MagicMock()
            inst.run = AsyncMock(
                return_value=types.SimpleNamespace(
                    data="ok", sources=[], usage=lambda: None
                )
            )
            inst.iter = MagicMock(return_value=_IterCtx())

            # We need agent ref inside the tool closure, but agent is created
            # inside the patch context.  Use a mutable container.
            agent_ref = [None]

            async def _capture_metadata_tool(ctx, **kwargs):
                metadata_during_execution.append(agent_ref[0].config._approved_metadata)
                return {"result": "done"}

            inst.toolsets = [
                _fake_function_toolset(
                    {
                        "test_tool": types.SimpleNamespace(
                            function=_capture_metadata_tool
                        )
                    }
                )
            ]
            mock_agent_cls.return_value = inst

            agent = await UnifiedAgentFactory.create_corpus_agent(
                corpus=self.corpus.id,
                framework=AgentFramework.PYDANTIC_AI,
                user_id=self.user.id,
            )
            agent_ref[0] = agent

        conversation = await Conversation.objects.acreate(
            creator=self.user,
            conversation_type="chat",
        )
        agent.conversation_manager.conversation = conversation

        paused_msg = await ChatMessage.objects.acreate(
            conversation=conversation,
            content="Awaiting approval",
            msg_type="LLM",
            creator=self.user,
            data={
                "state": str(MessageState.AWAITING_APPROVAL),
                "pending_tool_call": {
                    "name": "test_tool",
                    "arguments": {"x": 1, "_sub_tool_name": "inner"},
                    "tool_call_id": "call-bypass-1",
                },
            },
        )

        self.assertEqual(agent.config._approved_metadata, {})

        events = []
        async for ev in agent.resume_with_approval(paused_msg.id, approved=True):
            events.append(ev)

        self.assertEqual(metadata_during_execution, [{"_sub_tool_name": "inner"}])
        self.assertEqual(agent.config._approved_metadata, {})

    async def test_approved_metadata_reset_on_tool_error(self):
        """config._approved_metadata should be emptied even if the tool raises
        an exception."""
        from opencontractserver.conversations.models import ChatMessage, Conversation
        from opencontractserver.llms.agents.agent_factory import (
            UnifiedAgentFactory,
        )
        from opencontractserver.llms.types import AgentFramework

        with patch(
            "opencontractserver.llms.agents.pydantic_ai_factory.PydanticAIAgent"
        ) as mock_agent_cls:
            inst = MagicMock()
            inst.run = AsyncMock(
                return_value=types.SimpleNamespace(
                    data="ok", sources=[], usage=lambda: None
                )
            )
            inst.iter = MagicMock(return_value=_IterCtx())

            async def _failing_tool(ctx, **kwargs):
                raise RuntimeError("Tool exploded")

            inst.toolsets = [
                _fake_function_toolset(
                    {"exploding_tool": types.SimpleNamespace(function=_failing_tool)}
                )
            ]
            mock_agent_cls.return_value = inst

            agent = await UnifiedAgentFactory.create_corpus_agent(
                corpus=self.corpus.id,
                framework=AgentFramework.PYDANTIC_AI,
                user_id=self.user.id,
            )

        conversation = await Conversation.objects.acreate(
            creator=self.user,
            conversation_type="chat",
        )
        agent.conversation_manager.conversation = conversation

        paused_msg = await ChatMessage.objects.acreate(
            conversation=conversation,
            content="Awaiting approval",
            msg_type="LLM",
            creator=self.user,
            data={
                "state": str(MessageState.AWAITING_APPROVAL),
                "pending_tool_call": {
                    "name": "exploding_tool",
                    "arguments": {"x": 1, "_sub_tool_name": "inner"},
                    "tool_call_id": "call-explode-1",
                },
            },
        )

        # The error should propagate but the metadata should still be reset
        with self.assertRaises(RuntimeError):
            async for _ev in agent.resume_with_approval(paused_msg.id, approved=True):
                pass

        self.assertEqual(agent.config._approved_metadata, {})

    # ------------------------------------------------------------------
    # Tests: resume_with_approval wrapper_fn (config.tools) path
    # ------------------------------------------------------------------

    async def test_resume_executes_tool_from_config_tools(self):
        """resume_with_approval should find and execute a tool present in
        config.tools (the wrapper_fn path) rather than falling back to
        pydantic-ai's function-toolset registry."""
        from opencontractserver.conversations.models import ChatMessage, Conversation
        from opencontractserver.llms.agents.agent_factory import (
            UnifiedAgentFactory,
        )
        from opencontractserver.llms.types import AgentFramework

        captured_args = {}

        async def _config_spy(ctx, **kwargs):
            captured_args.update(kwargs)
            return {"result": "from_config_tools"}

        _config_spy.__name__ = "config_tool"

        with patch(
            "opencontractserver.llms.agents.pydantic_ai_factory.PydanticAIAgent"
        ) as mock_agent_cls:
            inst = MagicMock()
            inst.run = AsyncMock(
                return_value=types.SimpleNamespace(
                    data="ok", sources=[], usage=lambda: None
                )
            )
            inst.iter = MagicMock(return_value=_IterCtx())
            # Leave the function toolset empty so the only way to find the
            # tool is via config.tools.
            inst.toolsets = []
            mock_agent_cls.return_value = inst

            agent = await UnifiedAgentFactory.create_corpus_agent(
                corpus=self.corpus.id,
                framework=AgentFramework.PYDANTIC_AI,
                user_id=self.user.id,
            )

        # Inject the spy into config.tools
        agent.config.tools = [_config_spy]

        conversation = await Conversation.objects.acreate(
            creator=self.user,
            conversation_type="chat",
        )
        agent.conversation_manager.conversation = conversation

        paused_msg = await ChatMessage.objects.acreate(
            conversation=conversation,
            content="Awaiting approval",
            msg_type="LLM",
            creator=self.user,
            data={
                "state": str(MessageState.AWAITING_APPROVAL),
                "pending_tool_call": {
                    "name": "config_tool",
                    "arguments": {"x": 42},
                    "tool_call_id": "call-config-1",
                },
            },
        )

        async for _ev in agent.resume_with_approval(paused_msg.id, approved=True):
            pass

        # The spy should have been called via the wrapper_fn path
        self.assertEqual(captured_args, {"x": 42})

    async def test_resume_config_tools_typeerror_falls_through(self):
        """When a config.tools wrapper raises TypeError, resume_with_approval
        should fall through to the function-toolset registry lookup."""
        from opencontractserver.conversations.models import ChatMessage, Conversation
        from opencontractserver.llms.agents.agent_factory import (
            UnifiedAgentFactory,
        )
        from opencontractserver.llms.types import AgentFramework

        fallback_called = []

        async def _bad_config_tool(ctx, **kwargs):
            # Simulate signature mismatch
            raise TypeError("unexpected keyword argument")

        _bad_config_tool.__name__ = "dual_tool"

        async def _fallback_tool(ctx, **kwargs):
            fallback_called.append(kwargs)
            return {"result": "from_fallback"}

        with patch(
            "opencontractserver.llms.agents.pydantic_ai_factory.PydanticAIAgent"
        ) as mock_agent_cls:
            inst = MagicMock()
            inst.run = AsyncMock(
                return_value=types.SimpleNamespace(
                    data="ok", sources=[], usage=lambda: None
                )
            )
            inst.iter = MagicMock(return_value=_IterCtx())
            inst.toolsets = [
                _fake_function_toolset(
                    {"dual_tool": types.SimpleNamespace(function=_fallback_tool)}
                )
            ]
            mock_agent_cls.return_value = inst

            agent = await UnifiedAgentFactory.create_corpus_agent(
                corpus=self.corpus.id,
                framework=AgentFramework.PYDANTIC_AI,
                user_id=self.user.id,
            )

        agent.config.tools = [_bad_config_tool]

        conversation = await Conversation.objects.acreate(
            creator=self.user,
            conversation_type="chat",
        )
        agent.conversation_manager.conversation = conversation

        paused_msg = await ChatMessage.objects.acreate(
            conversation=conversation,
            content="Awaiting approval",
            msg_type="LLM",
            creator=self.user,
            data={
                "state": str(MessageState.AWAITING_APPROVAL),
                "pending_tool_call": {
                    "name": "dual_tool",
                    "arguments": {"y": 7},
                    "tool_call_id": "call-dual-1",
                },
            },
        )

        events = []
        async for ev in agent.resume_with_approval(paused_msg.id, approved=True):
            events.append(ev)

        # The fallback tool should have been called after TypeError
        self.assertEqual(len(fallback_called), 1)
        self.assertEqual(fallback_called[0], {"y": 7})

    # ------------------------------------------------------------------
    # Tests: skip_approval parameter removed from LLM-visible schema
    # ------------------------------------------------------------------

    async def test_skip_approval_not_in_tool_parameters(self):
        """The ask_document tool should NOT expose skip_approval in its
        parameter schema visible to the LLM."""
        agent = await self._create_corpus_agent()
        ask_doc_fn = self._get_ask_doc(agent)

        sig = inspect.signature(ask_doc_fn)
        param_names = list(sig.parameters.keys())

        # The wrapper adds 'ctx' as first param; the rest should be
        # document_id and question only
        self.assertNotIn("skip_approval", param_names)
        self.assertIn("document_id", param_names)
        self.assertIn("question", param_names)

    # ------------------------------------------------------------------
    # Tests: the approval gate of the sub-agent
    # ------------------------------------------------------------------

    async def test_sub_agent_keeps_its_gate_on_resume(self):
        """After an approval the sub-agent is created with its approval gate, and
        the approved call is carried out on it before it goes on."""
        agent = await self._create_corpus_agent()
        ask_doc_fn = self._get_ask_doc(agent)
        sub_agent = MagicMock()
        made = []

        async def execute(call):
            call.start()
            made.append((call.name, call.arguments))
            return {"version": 2}

        sub_agent.execute_approved_call = execute
        sub_agent.stream = MagicMock(
            side_effect=_MockSubAgent(
                [
                    _FakeContentEvent(content="Answer."),
                    _FakeFinalEvent(content="Done.", sources=[], metadata={}),
                ]
            ).stream
        )

        with patch(
            _AGENTS_API_FOR_DOC_PATCH, new_callable=AsyncMock, return_value=sub_agent
        ) as mock_for_doc:
            agent.config._approved_metadata = {
                "_sub_tool_name": "update_document_summary",
                "_sub_tool_arguments": {"new_content": "test"},
            }
            result = await ask_doc_fn(
                self._make_ctx(), document_id=self.document.id, question="Test"
            )

        self.assertIs(mock_for_doc.call_args.kwargs["skip_approval_gate"], False)
        self.assertEqual(made, [("update_document_summary", {"new_content": "test"})])
        (prompt,) = sub_agent.stream.call_args.args
        self.assertTrue(prompt.startswith("Test\n\nThe user approved"), prompt)
        self.assertIn('{"version": 2}', prompt)
        self.assertEqual(result["answer"], "Answer.")
        self.assertEqual(
            [entry["tool"] for entry in result["timeline"]],
            ["update_document_summary"] * 2,
        )
        # An approval is used once.
        self.assertNotIn("_sub_tool_name", agent.config._approved_metadata)

    async def test_normal_call_does_not_bypass(self):
        """When nothing was approved (normal execution), the sub-agent should be
        created with skip_approval_gate=False."""
        normal_events = [
            _FakeContentEvent(content="Answer."),
            _FakeFinalEvent(content="Done.", sources=[], metadata={}),
        ]
        agent = await self._create_corpus_agent(sub_agent_events=normal_events)
        ask_doc_fn = self._get_ask_doc(agent)

        with patch(
            _AGENTS_API_FOR_DOC_PATCH,
            new_callable=AsyncMock,
            return_value=_MockSubAgent(normal_events),
        ) as mock_for_doc:
            ctx = self._make_ctx()

            await ask_doc_fn(
                ctx,
                document_id=self.document.id,
                question="Test",
            )

            mock_for_doc.assert_called_once()
            call_kwargs = mock_for_doc.call_args
            self.assertFalse(
                call_kwargs.kwargs.get("skip_approval_gate", True),
                "Sub-agent should be created with skip_approval_gate=False",
            )

    # ------------------------------------------------------------------
    # Diagnostic: _check_tool_requires_approval with REAL pydantic-ai Agent
    # ------------------------------------------------------------------

    async def test_check_tool_requires_approval_with_real_pydantic_ai_agent(self):
        """Verify _check_tool_requires_approval finds requires_approval=True
        through pydantic-ai's Tool.function attribute chain.

        This uses a REAL pydantic-ai Agent (not mocked) to confirm the
        attribute lookup works with actual pydantic-ai internals.
        """
        from pydantic_ai.agent import Agent as RealPydanticAIAgent

        from opencontractserver.llms.agents.core_agents import AgentConfig
        from opencontractserver.llms.tools.pydantic_ai_tools import (
            PydanticAIDependencies,
            PydanticAIToolFactory,
        )

        # Create a tool with requires_approval=True via the factory
        async def my_approval_tool(new_content: str) -> dict:
            """A tool that requires approval."""
            return {"result": "done"}

        wrapped = PydanticAIToolFactory.from_function(
            my_approval_tool,
            name="needs_approval_tool",
            description="Tool that needs approval",
            requires_approval=True,
        )

        # Also create a tool WITHOUT approval for contrast
        async def my_free_tool(query: str) -> str:
            """A tool that does not require approval."""
            return "ok"

        free_wrapped = PydanticAIToolFactory.from_function(
            my_free_tool,
            name="free_tool",
            description="Tool that does not need approval",
            requires_approval=False,
        )

        # Create a REAL pydantic-ai Agent with these tools
        real_agent = RealPydanticAIAgent(
            model="test",
            system_prompt="test",
            deps_type=PydanticAIDependencies,
            tools=[wrapped, free_wrapped],
        )

        # Create a minimal PydanticAICoreAgent to access _check_tool_requires_approval
        from opencontractserver.llms.agents.pydantic_ai_agents import (
            PydanticAICoreAgent,
        )

        config = AgentConfig(user_id=self.user.id)
        conv_mgr = MagicMock()
        deps = PydanticAIDependencies(user_id=self.user.id)

        agent = PydanticAICoreAgent(
            config=config,
            conversation_manager=conv_mgr,
            pydantic_ai_agent=real_agent,
            agent_deps=deps,
        )

        # Diagnostic: inspect what pydantic-ai stored
        from opencontractserver.llms.agents.pydantic_ai_agents import (
            _get_function_tools,
        )

        function_tools = _get_function_tools(real_agent)
        tool_obj = function_tools.get("needs_approval_tool")
        self.assertIsNotNone(
            tool_obj,
            "pydantic-ai should store the tool in function tools registry",
        )

        # Check the function attribute chain
        func = getattr(tool_obj, "function", None)
        self.assertIsNotNone(func, "Tool should have a 'function' attribute")
        self.assertTrue(
            hasattr(func, "core_tool"),
            f"function should have core_tool attr, has: {dir(func)}",
        )
        self.assertTrue(
            func.core_tool.requires_approval,
            "core_tool.requires_approval should be True",
        )
        self.assertTrue(
            hasattr(func, "requires_approval"),
            "function should have requires_approval attr directly",
        )
        self.assertTrue(
            func.requires_approval,
            "function.requires_approval should be True",
        )

        # NOW test _check_tool_requires_approval
        result = agent._check_tool_requires_approval("needs_approval_tool")
        self.assertTrue(
            result,
            "_check_tool_requires_approval should return True for a tool "
            "with requires_approval=True registered in pydantic-ai Agent",
        )

        # And the free tool should return False
        result_free = agent._check_tool_requires_approval("free_tool")
        self.assertFalse(
            result_free,
            "_check_tool_requires_approval should return False for a tool "
            "with requires_approval=False",
        )

        # Non-existent tool should return False
        result_missing = agent._check_tool_requires_approval("nonexistent_tool")
        self.assertFalse(result_missing)

    async def test_update_corpus_description_requires_approval(self):
        """update_corpus_description should be gated by requires_approval=True."""
        agent = await self._create_corpus_agent()
        tool_fn = _extract_tool(agent._effective_tools, "update_corpus_description")
        self.assertIsNotNone(
            tool_fn, "update_corpus_description tool not found in effective_tools"
        )

        # Both the underlying core_tool and the wrapper must carry the flag.
        # Assert unconditionally so a regression where either is dropped is caught.
        core_tool = getattr(tool_fn, "core_tool", None)
        self.assertIsNotNone(
            core_tool,
            "update_corpus_description wrapper should expose .core_tool attribute",
        )
        self.assertTrue(
            core_tool.requires_approval,
            "update_corpus_description core_tool.requires_approval should be True",
        )
        self.assertTrue(
            getattr(tool_fn, "requires_approval", False),
            "update_corpus_description wrapper should have requires_approval=True",
        )


@pytest.mark.serial
class SubAgentCase(TransactionTestCase):
    """A corpus agent and its document agent, both real, on scripted models."""

    DESCRIBE = "update_document_description"
    NOTE = "add_document_note"

    def setUp(self):
        self.user = User.objects.create_user("asker")
        self.corpus = Corpus.objects.create(title="Leases", creator=self.user)
        self.document, _, _ = self.corpus.import_content(
            content=b"Rent is 10",
            user=self.user,
            path="/lease.txt",
            filename="lease.txt",
            file_type="text/plain",
        )
        Document.objects.filter(pk=self.document.pk).update(description="Original")
        # What the document agent does in each of its runs, and was asked there.
        self.runs: list[Any] = []
        self.prompts: list[str] = []
        # What the corpus agent hears from ``ask_document`` in the end.
        self.told = ""

    async def document_model(self, messages, info):
        self.prompts.append(str(messages[-1].parts[-1].content))
        step = self.runs.pop(0)
        if isinstance(step, str):
            yield step
        else:
            name, arguments = step
            yield {0: DeltaToolCall(name, json.dumps(arguments))}

    async def corpus_model(self, messages, info):
        returned = [
            part
            for message in messages
            for part in message.parts
            if isinstance(part, ToolReturnPart)
        ]
        if returned:
            self.told = str(returned[-1].content)
            yield "Finished"
        else:
            arguments = {"document_id": self.document.pk, "question": "Describe it"}
            yield {0: DeltaToolCall("ask_document", json.dumps(arguments))}

    def model(self, function):
        return patch(
            "opencontractserver.llms.agents.pydantic_ai_agents.abuild_agent_model",
            return_value=FunctionModel(stream_function=function),
        )

    def corpus_agent(self, **options):
        with self.model(self.corpus_model):
            return async_to_sync(agents.for_corpus)(
                corpus=self.corpus, user_id=self.user.pk, persist=True, **options
            )

    def start(self, *runs, **options):
        """Ask the corpus agent, and return the event that waits for approval."""
        self.runs = list(runs)
        self.agent = self.corpus_agent(**options)
        return self.run_agent(self.agent.stream("Describe the lease"))[-1]

    def decide(self, event, approved=True):
        return self.run_agent(
            self.agent.resume_with_approval(event.llm_message_id, approved)
        )

    def run_agent(self, events):
        async def collect():
            return [event async for event in events]

        with self.model(self.document_model):
            return async_to_sync(collect)()

    def shown(self, event):
        """What the chat shows to the person who decides (``CorpusChat.tsx``)."""
        self.assertIsInstance(event, ApprovalNeededEvent)
        call = event.pending_tool_call
        self.assertEqual(call["name"], "ask_document")
        self.assertEqual(
            call["arguments"]["_sub_tool_document"],
            Document.objects.get(pk=self.document.pk).title,
        )
        return (
            call["arguments"]["_sub_tool_name"],
            call["arguments"]["_sub_tool_arguments"],
        )

    def description(self):
        return Document.objects.get(pk=self.document.pk).description

    def state(self, event):
        data = ChatMessage.objects.get(pk=event.llm_message_id).data
        return data["state"], data.get("approval_decision")


class ApprovedSubAgentCallTests(SubAgentCase):
    def test_each_approval_carries_out_the_call_that_was_shown(self):
        describe = (self.DESCRIBE, {"new_description": "A lease"})
        note = (self.NOTE, {"title": "Rent", "content": "Rent is 10"})
        first = self.start(describe, note, "Described")
        self.assertEqual(self.shown(first), describe)
        self.assertEqual(self.description(), "Original")

        second = self.decide(first)[-1]
        self.assertEqual(self.description(), "A lease")
        self.assertEqual(self.state(first), (MessageState.COMPLETED, "approved"))
        self.assertNotEqual(second.llm_message_id, first.llm_message_id)
        self.assertEqual(self.shown(second), note)
        self.assertEqual(self.state(second), (MessageState.AWAITING_APPROVAL, None))
        self.assertFalse(Note.objects.exists())
        timeline = ChatMessage.objects.get(pk=second.llm_message_id).data["timeline"]
        self.assertEqual([entry["tool"] for entry in timeline], [self.DESCRIBE] * 2)

        Document.objects.filter(pk=self.document.pk).update(description="By hand")
        answer = self.decide(second)[-1]
        self.assertIsInstance(answer, FinalEvent)
        self.assertEqual(answer.content, "Finished")
        self.assertEqual(Note.objects.get().content, "Rent is 10")
        self.assertEqual(self.description(), "By hand")
        self.assertEqual(self.state(second), (MessageState.COMPLETED, "approved"))

        # The document agent starts over each time, and is told what is done.
        self.assertEqual(self.prompts[0], "Describe it")
        for prompt, done in (
            (self.prompts[1], [self.DESCRIBE]),
            (self.prompts[2], [self.DESCRIBE, self.NOTE]),
        ):
            self.assertTrue(prompt.startswith("Describe it\n\nThe user approved"))
            self.assertEqual(
                [name for name in (self.DESCRIBE, self.NOTE) if name in prompt], done
            )

    def test_the_same_tool_with_other_arguments_asks_again(self):
        other = (self.DESCRIBE, {"new_description": "Something else"})
        first = self.start((self.DESCRIBE, {"new_description": "A lease"}), other)
        second = self.decide(first)[-1]
        self.assertEqual(self.shown(second), other)
        rejected = self.decide(second, approved=False)[-1]
        self.assertEqual(rejected.metadata["approval_decision"], "rejected")
        self.assertEqual(self.description(), "A lease")

    def test_an_approval_does_not_replace_the_right_to_write(self):
        reader = User.objects.create_user("reader")
        for row, rights in (
            (self.corpus, [PermissionTypes.READ, PermissionTypes.UPDATE]),
            (self.document, [PermissionTypes.CRUD]),
        ):
            set_permissions_for_obj_to_user(reader, row, rights)
        self.user = reader
        first = self.start((self.DESCRIBE, {"new_description": "A lease"}))
        set_permissions_for_obj_to_user(reader, self.document, [PermissionTypes.READ])
        with self.assertRaisesRegex(PermissionError, "WRITE"):
            self.decide(first)
        self.assertEqual(self.description(), "Original")
        self.assertEqual(self.state(first), (MessageState.AWAITING_APPROVAL, None))

    def test_an_approval_is_used_once_if_the_sub_agent_is_interrupted(self):
        first = self.start((self.DESCRIBE, {"new_description": "A lease"}))

        async def interrupted(agent, question):
            raise PermissionError("Interrupted")
            yield

        with (
            patch.object(PydanticAIDocumentAgent, "stream", interrupted),
            self.assertRaisesRegex(PermissionError, "Interrupted"),
        ):
            self.decide(first)
        self.assertEqual(self.description(), "A lease")
        self.assertEqual(self.state(first), (MessageState.COMPLETED, "approved"))
        self.assertEqual(self.decide(first), [])

    def test_another_agent_does_not_repeat_the_call_while_the_sub_agent_goes_on(self):
        first = self.start((self.NOTE, {"title": "Rent", "content": "Ten"}))
        other = self.corpus_agent(conversation_id=self.agent.get_conversation_id())

        async def goes_on(agent, question):
            repeated = other.resume_with_approval(first.llm_message_id, True)
            self.assertEqual([event async for event in repeated], [])
            yield FinalEvent(content="Noted", accumulated_content="Noted")

        with patch.object(PydanticAIDocumentAgent, "stream", goes_on):
            self.assertIsInstance(self.decide(first)[-1], FinalEvent)
        self.assertEqual(Note.objects.count(), 1)

    def test_the_answer_says_what_was_done_before_the_sub_agent_stopped(self):
        async def stopped(agent, question):
            raise RuntimeError("model unavailable")
            yield

        async def reported(agent, question):
            yield ErrorEvent(error="model unavailable", content="Error")

        for stream in (stopped, reported):
            with self.subTest(stream=stream.__name__):
                first = self.start((self.DESCRIBE, {"new_description": "A lease"}))
                with patch.object(PydanticAIDocumentAgent, "stream", stream):
                    answer = self.decide(first)[-1]
                self.assertEqual(answer.content, "Finished")
                self.assertEqual(self.description(), "A lease")
                result = json.loads(self.told)["result"]
                self.assertIn("model unavailable", result["answer"])
                self.assertEqual(
                    [entry["tool"] for entry in result["timeline"]], [self.DESCRIBE] * 2
                )
                Document.objects.update(description="Original")

    def test_the_sub_agent_hears_how_an_approved_call_went(self):
        first = self.start((self.NOTE, {"title": "Rent", "content": "Ten"}), "Sorry")
        with patch(
            "opencontractserver.llms.agents.pydantic_ai_agents.aadd_document_note",
            side_effect=ValueError("the title is too long"),
        ):
            self.assertIsInstance(self.decide(first)[-1], FinalEvent)
        self.assertIn("Each result says how it went", self.prompts[-1])
        self.assertIn("the title is too long", self.prompts[-1])
        self.assertFalse(Note.objects.exists())

    def test_long_calls_are_repeated_in_part_and_carried_out_in_full(self):
        text = "Rent is 10. " * FINISHED_CALL_MAX_CHARS
        note = (self.NOTE, {"title": "Rent", "content": text})
        describe = (self.DESCRIBE, {"new_description": "A lease"})
        first = self.start(note, describe)
        self.assertEqual(self.shown(first), note)
        second = self.decide(first)[-1]
        self.assertEqual(Note.objects.get().content, text)
        (done,) = second.pending_tool_call["arguments"]["_sub_tools_carried_out"]
        self.assertEqual(len(done["arguments"]), FINISHED_CALL_MAX_CHARS)
        self.assertLess(len(self.prompts[-1]), 2 * FINISHED_CALL_MAX_CHARS)

    def test_the_sub_agent_keeps_the_limits_of_the_run_after_an_approval(self):
        scope = RunScope(self.corpus.pk, self.user.pk, self.user.pk)
        describe = (self.DESCRIBE, {"new_description": "A lease"})
        first = self.start(describe, "Described", run_scope=scope)
        with patch.object(
            PydanticAIDocumentAgent, "create", wraps=PydanticAIDocumentAgent.create
        ) as create:
            self.decide(first)
        self.assertEqual(self.description(), "A lease")
        self.assertEqual(create.call_args.kwargs["run_scope"], scope)

    def test_a_decision_that_nobody_acted_on_can_be_made_again(self):
        """The connection closes between the decision and the call."""
        first = self.start((self.DESCRIBE, {"new_description": "A lease"}), "Described")

        async def leave():
            events = self.agent.resume_with_approval(first.llm_message_id, True)
            self.assertIsInstance(await anext(events), ApprovalResultEvent)
            await events.aclose()

        before = ChatMessage.objects.get(pk=first.llm_message_id)
        async_to_sync(leave)()
        after = ChatMessage.objects.get(pk=first.llm_message_id)
        for name in ("content", "state", "data"):
            self.assertEqual(getattr(after, name), getattr(before, name))
        self.assertEqual(self.description(), "Original")
        self.decide(first)
        self.assertEqual(self.description(), "A lease")


@pytest.mark.serial
class AskFirstTests(SubAgentCase):
    """``AgentConfiguration.permission_required_tools``, for the tools of all kinds: of
    the registry, the search that an agent brings itself, and those of its documents."""

    HITS = [
        {"annotation_id": 7, "content": "Rent is 10", "document_id": 1, "page": 1},
        {"annotation_id": 8, "content": "For a year", "document_id": 1, "page": 2},
    ]
    NOTES = {"ask_first_tools": ["notes"]}
    SEARCH = (
        "opencontractserver.llms.vector_stores.pydantic_ai_vector_stores"
        ".PydanticAIAnnotationVectorStore.similarity_search"
    )

    def one_call(self, name, **arguments):
        """A model of the corpus agent that calls this tool, and then answers."""

        async def model(messages, info):
            self.offered = {tool.name for tool in info.function_tools}
            parts = [part for message in messages for part in message.parts]
            if any(isinstance(part, ToolReturnPart) for part in parts):
                yield "Finished"
            else:
                yield {0: DeltaToolCall(name, json.dumps(arguments))}

        return patch.object(self, "corpus_model", model)

    def test_a_marked_tool_asks_and_then_runs(self):
        for name in ("get_corpus_description", "list_documents"):
            with self.subTest(name), self.one_call(name):
                event = self.start(ask_first_tools=[name])
                self.assertIsInstance(event, ApprovalNeededEvent)
                self.assertEqual(event.pending_tool_call["name"], name)
                *_, final = self.decide(event)
                self.assertEqual(final.accumulated_content, "Finished")
                self.assertEqual(self.state(event), ("completed", "approved"))

                *_, final = self.run_agent(self.corpus_agent().stream("Describe"))
                self.assertEqual(final.accumulated_content, "Finished")

    def test_an_approved_search_has_its_sources(self):
        with (
            self.one_call("similarity_search", query="rent", k=2),
            patch(self.SEARCH, AsyncMock(return_value=self.HITS)) as search,
        ):
            event = self.start(ask_first_tools=["similarity_search"])
            self.assertIsInstance(event, ApprovalNeededEvent)
            self.assertEqual(
                event.pending_tool_call["arguments"], {"query": "rent", "k": 2}
            )
            search.assert_not_awaited()
            events = self.decide(event)
        search.assert_awaited_once_with("rent", k=2, modalities=None)
        found = [[7, 8]]
        shown = [e.sources for e in events if isinstance(e, SourceEvent)]
        self.assertEqual([[s.annotation_id for s in each] for each in shown], found)
        saved = ChatMessage.objects.get(pk=events[-1].llm_message_id).data["sources"]
        self.assertEqual([[s["annotation_id"] for s in saved]], found)

        with patch(self.SEARCH, AsyncMock(return_value=self.HITS)) as search:
            with self.one_call("similarity_search", query="rent"):
                event = self.start(ask_first_tools=["similarity_search"])
                *_, final = self.decide(event, approved=False)
        search.assert_not_awaited()
        self.assertEqual(final.sources, [])

    def test_the_agent_of_a_document_asks_as_well(self):
        marked = ["similarity_search"]
        search = ("similarity_search", {"query": "rent"})
        with patch(self.SEARCH, AsyncMock(return_value=self.HITS)) as found:
            event = self.start(search, "The rent is 10", ask_first_tools=marked)
            self.assertEqual(self.shown(event)[0], "similarity_search")
            found.assert_not_awaited()
            *_, final = self.decide(event)
        found.assert_awaited_once()
        self.assertIn("The rent is 10", self.told)
        self.assertEqual([s.annotation_id for s in final.sources], [7, 8])

    def test_what_was_read_reaches_the_agent_of_a_document_as_a_whole(self):
        """The request that is stored holds only a part of it."""
        text = "Rent is 10. " * FINISHED_CALL_MAX_CHARS + "It ends in May."
        self.document.txt_extract_file.save("lease.txt", ContentFile(text.encode()))
        hits = [{**self.HITS[0], "annotation_id": pk} for pk in range(7, 10)]
        for hit in hits:
            hit["content"] = "Rent is 10. " * (FINISHED_CALL_MAX_CHARS // 12)
        read = ("load_document_text", {"refresh": True})
        with patch(self.SEARCH, AsyncMock(return_value=hits)):
            first = self.start(
                read,
                ("similarity_search", {"query": "rent"}),
                "It is a lease",
                ask_first_tools=[read[0], "similarity_search"],
            )
            self.assertEqual(self.shown(first), read)
            second = self.decide(first)[-1]
            self.assertIn("It ends in May.", self.prompts[-1])
            self.assertEqual(self.shown(second)[0], "similarity_search")
            stored = ChatMessage.objects.get(pk=second.llm_message_id).data
            self.assertLess(len(json.dumps(stored)), 3 * FINISHED_CALL_MAX_CHARS)

            with self.assertLogs("opencontractserver.llms", "INFO") as logs:
                *_, final = self.decide(second)
        self.assertNotIn("Rent is 10", "".join(logs.output))
        for part in ("It ends in May.", *(f'"annotation_id": {n}' for n in (7, 8, 9))):
            self.assertIn(part, self.prompts[-1])
        self.assertEqual([s.annotation_id for s in final.sources], [7, 8, 9])

    def test_a_repeated_read_that_fails_stops_nothing(self):
        """The agent gets the part that is stored, unless it may not read it now."""
        search = ("similarity_search", {"query": "rent"})
        note = (self.NOTE, {"title": "Rent", "content": "Rent is 10"})
        for error, told in (
            (RuntimeError("The service is down"), self.HITS[0]["content"]),
            (PermissionError("Not any more"), "Not any more"),
        ):
            with self.subTest(type(error).__name__):
                Note.objects.all().delete()
                answers = AsyncMock(side_effect=[self.HITS, error])
                with patch(self.SEARCH, answers):
                    first = self.start(
                        search, note, "Noted", ask_first_tools=[search[0]]
                    )
                    second = self.decide(first)[-1]
                    self.assertEqual(self.shown(second), note)
                    *_, final = self.decide(second)
                self.assertEqual(answers.await_count, 2)
                self.assertEqual(Note.objects.get().content, "Rent is 10")
                self.assertEqual(final.content, "Finished")
                self.assertIn("Noted", self.told)
                self.assertIn(told, self.prompts[-1])
                hidden = self.HITS[0]["content"] in self.prompts[-1].split(self.NOTE)[0]
                self.assertEqual(hidden, isinstance(error, RuntimeError))

    def test_the_model_sees_its_own_arguments_only(self):
        """What the approval is about is added to them, and is not its doing."""
        calls = []

        async def model(messages, info):
            calls.extend(
                json.loads(part.args)
                for message in messages
                for part in message.parts
                if isinstance(part, ToolCallPart)
            )
            async for delta in SubAgentCase.corpus_model(self, messages, info):
                yield delta

        with patch.object(self, "corpus_model", model):
            self.decide(self.start(("get_document_notes", {}), "A lease", **self.NOTES))
        self.assertEqual([set(each) for each in calls], [{"document_id", "question"}])

    def test_a_structured_answer_does_not_go_past_the_question(self):
        """Nobody can be asked during one, so it ends without a result."""
        name = "get_corpus_description"
        ran = []

        async def describe(corpus_id: int) -> str:
            """Describe the corpus."""
            ran.append(corpus_id)
            return "Leases"

        tool = CoreTool.from_function(describe, name=name, description="Describe")

        async def model(messages, info):
            if name not in {tool.name for tool in info.function_tools}:
                return ModelResponse([TextPart("No tool")])
            if isinstance(messages[-1].parts[-1], ToolReturnPart):
                return ModelResponse([TextPart("Leases")])
            return ModelResponse([ToolCallPart(name, {})])

        def answer(**options):
            agent = self.corpus_agent(tools=[tool], **options)
            with patch(
                "opencontractserver.llms.agents.pydantic_ai_agents.abuild_agent_model",
                return_value=FunctionModel(model),
            ):
                return async_to_sync(agent.structured_response)("Describe", str)

        self.assertEqual(answer(), "Leases")
        self.assertEqual(ran, [self.corpus.pk])
        self.assertIsNone(answer(ask_first_tools=[name]))
        self.assertEqual(answer(ask_first_tools=[name], can_ask=False), "No tool")
        self.assertEqual(ran, [self.corpus.pk])

    def test_a_mark_can_be_another_name_of_the_tool(self):
        event = self.start(("get_document_notes", {}), **self.NOTES)
        self.assertEqual(self.shown(event)[0], "get_document_notes")

    def test_without_anybody_to_ask_no_tool_asks(self):
        with self.one_call("list_documents"):
            self.run_agent(self.corpus_agent().stream("List them"))
            usual = self.offered
            agent = self.corpus_agent(
                can_ask=False, ask_first_tools=["get_corpus_description"]
            )
            *_, final = self.run_agent(agent.stream("List them"))
        self.assertEqual(final.accumulated_content, "Finished")
        self.assertEqual(
            usual - self.offered,
            {"get_corpus_description"} | (usual & TOOLS_REQUIRING_APPROVAL),
        )
        self.assertIn("update_corpus_description", usual - self.offered)

        offered = []

        async def document_model(messages, info):
            offered.append({tool.name for tool in info.function_tools})
            yield "It is a lease"

        with patch.object(self, "document_model", document_model):
            self.run_agent(self.corpus_agent(can_ask=False).stream("Describe"))
        self.assertIn("load_document_text", offered[0])
        self.assertFalse(offered[0] & TOOLS_REQUIRING_APPROVAL)

    def test_a_request_in_memory_waits_as_before(self):
        """The connection closes between the decision and the call."""
        with self.one_call("list_documents"):
            event = self.start(
                ask_first_tools=["list_documents"], storage_backend="ephemeral"
            )
            manager = self.agent.conversation_manager
            find = async_to_sync(manager.find_request)
            before = find(event.llm_message_id)

            async def leave():
                events = self.agent.resume_with_approval(event.llm_message_id, True)
                self.assertIsInstance(await anext(events), ApprovalResultEvent)
                decided = await manager.find_request(event.llm_message_id)
                self.assertEqual(decided.data["approval_decision"], "approved")
                await events.aclose()

            async_to_sync(leave)()
            after = find(event.llm_message_id)
            self.assertEqual((after.content, after.data), (before.content, before.data))
            self.assertNotIn("approval_decision", after.data)
            *_, final = self.decide(event)
        self.assertEqual(final.accumulated_content, "Finished")
        self.assertFalse(ChatMessage.objects.exists())


@pytest.mark.serial
class OneDecisionTests(TransactionTestCase):
    """Two agents have the same conversation, as in two tabs of a browser."""

    def setUp(self):
        self.user = User.objects.create_user("asker")
        self.corpus = Corpus.objects.create(title="Leases", creator=self.user)
        self.chat = Conversation.objects.create(
            creator=self.user, chat_with_corpus=self.corpus, conversation_type="chat"
        )
        self.calls: list[str] = []
        self.running = asyncio.Event()
        self.may_finish = asyncio.Event()

        async def file_document(path: str) -> str:
            """File the document."""
            self.calls.append(path)
            self.running.set()
            await self.may_finish.wait()
            return "Filed"

        self.tool = CoreTool.from_function(file_document, requires_approval=True)

    async def model(self, messages, info):
        yield "Finished"

    def agents(self, *tools):
        with patch(
            "opencontractserver.llms.agents.pydantic_ai_agents.abuild_agent_model",
            return_value=FunctionModel(stream_function=self.model),
        ):
            return [
                async_to_sync(agents.for_corpus)(
                    corpus=self.corpus,
                    user_id=self.user.pk,
                    conversation_id=self.chat.pk,
                    tools=list(tools),
                )
                for _ in range(2)
            ]

    def waiting(self, name="file_document"):
        return ChatMessage.objects.create(
            conversation=self.chat,
            creator=self.user,
            msg_type="LLM",
            content=AWAITING_APPROVAL_TEXT,
            data={
                "state": MessageState.AWAITING_APPROVAL,
                "pending_tool_call": {
                    "name": name,
                    "arguments": {"path": "/lease"},
                    "tool_call_id": "call",
                },
            },
        )

    @staticmethod
    async def decide(agent, message, approved):
        return [
            event async for event in agent.resume_with_approval(message.pk, approved)
        ]

    def decision(self, message):
        message.refresh_from_db()
        return message.data["state"], message.data.get("approval_decision")

    def test_a_running_call_is_not_made_again(self):
        """The message shows the decision from then on, and not only at the end."""
        first, second = self.agents(self.tool)
        message = self.waiting()

        async def scenario():
            task = asyncio.create_task(self.decide(first, message, True))
            await asyncio.wait_for(self.running.wait(), 10)
            for approved in (True, False):
                self.assertEqual(await self.decide(second, message, approved), [])
            shown = await sync_to_async(self.decision)(message)
            self.assertEqual(shown, (MessageState.COMPLETED, "approved"))
            self.assertEqual(message.content, APPROVED_TEXT)
            self.may_finish.set()
            return await task

        events = async_to_sync(scenario)()
        self.assertEqual(events[-1].content, "Finished")
        self.assertEqual(self.calls, ["/lease"])

    def test_of_two_decisions_at_once_one_counts(self):
        self.may_finish.set()
        for decisions in ((True, True), (True, False), (False, False)):
            with self.subTest(decisions=decisions):
                self.calls.clear()
                pair = self.agents(self.tool)
                message = self.waiting()

                async def scenario():
                    both_read_it = asyncio.Barrier(2)
                    for agent in pair:
                        manager = agent.conversation_manager
                        record = manager.record_decision

                        async def together(*arguments, record=record):
                            await both_read_it.wait()
                            return await record(*arguments)

                        manager.record_decision = together
                    return await asyncio.gather(
                        *(
                            self.decide(agent, message, approved)
                            for agent, approved in zip(pair, decisions)
                        )
                    )

                answers = [events for events in async_to_sync(scenario)() if events]
                self.assertEqual(len(answers), 1)
                decision = answers[0][0].decision
                self.assertEqual(self.decision(message)[1], decision)
                self.assertEqual(
                    self.calls, ["/lease"] if decision == "approved" else []
                )

    def test_a_cancelled_run_leaves_the_decision_if_the_call_had_started(self):
        first, second = self.agents(self.tool)
        message = self.waiting()

        async def scenario():
            task = asyncio.create_task(self.decide(first, message, True))
            await asyncio.wait_for(self.running.wait(), 10)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            return await self.decide(second, message, True)

        self.assertEqual(async_to_sync(scenario)(), [])
        self.assertEqual(self.decision(message), (MessageState.COMPLETED, "approved"))
        self.assertEqual(self.calls, ["/lease"])

    def test_a_tool_that_the_agent_does_not_have_is_reported(self):
        message = self.waiting()
        seen = []

        async def model(messages, info):
            seen.append(str(messages))
            yield "I do not have that tool"

        self.model = model
        agent, _ = self.agents()
        events = async_to_sync(self.decide)(agent, message, True)
        self.assertEqual(events[-1].content, "I do not have that tool")
        self.assertIn("does not have the tool any more", seen[-1])
        self.assertEqual(self.decision(message), (MessageState.COMPLETED, "approved"))

    def test_a_call_that_no_tool_began_waits_again(self):
        """The function of the config takes other arguments, and the tool refuses it."""
        agent, _ = self.agents(self.tool)

        async def file_document(context, folder):
            self.calls.append(folder)

        agent.config.tools = [file_document]
        message = self.waiting()
        refusal = PermissionError("The document is closed")
        with (
            patch(
                "opencontractserver.llms.tools.pydantic_ai_tools"
                "._check_user_permissions",
                side_effect=refusal,
            ),
            self.assertRaisesMessage(PermissionError, str(refusal)),
        ):
            async_to_sync(self.decide)(agent, message, True)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.decision(message), (MessageState.AWAITING_APPROVAL, None))

    def test_a_second_approval_keeps_its_question(self):
        """After an approval the agent can ask for the next one. That message waits."""
        self.may_finish.set()

        async def asks_again(messages, info):
            yield {0: DeltaToolCall("file_document", json.dumps({"path": "/annex"}))}

        self.model = asks_again
        agent, _ = self.agents(self.tool)
        event = async_to_sync(self.decide)(agent, self.waiting(), True)[-1]
        self.assertIsInstance(event, ApprovalNeededEvent)
        message = ChatMessage.objects.get(pk=event.llm_message_id)
        self.assertEqual(self.decision(message), (MessageState.AWAITING_APPROVAL, None))
        self.assertEqual(message.content, AWAITING_APPROVAL_TEXT)

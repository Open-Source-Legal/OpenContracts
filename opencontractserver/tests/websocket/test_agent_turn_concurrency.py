"""Agent turns run in the background of the socket's message loop.

These tests drive ``config.asgi.application`` with real frames, so Channels'
own dispatch loop decides when each frame is read. Only the agent is scripted.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from threading import Event
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from urllib.parse import urlencode

import pytest
from channels.db import database_sync_to_async
from django.test import override_settings

from config.ratelimit.rates import RateLimits
from config.websocket.consumers.unified_agent_conversation import UnifiedAgentConsumer
from config.websocket.middleware import WS_AUTH_SUBPROTOCOL
from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.conversations.models import ChatMessage, Conversation
from opencontractserver.llms.agents.core_agents import (
    AgentConfig,
    ApprovalNeededEvent,
    ContentEvent,
    CoreAgentBase,
    CoreConversationManager,
    FinalEvent,
    MessageState,
)
from opencontractserver.shared.openings import Openings
from opencontractserver.tests.base import WebsocketFixtureBaseTestCase
from opencontractserver.tests.websocket_communicator import WebsocketCommunicator
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id

CONSUMER = "config.websocket.consumers.unified_agent_conversation"
CONDUCTOR_MESSAGE_ID = 7


def _content(text: str) -> ContentEvent:
    return ContentEvent(
        content=text,
        user_message_id=CONDUCTOR_MESSAGE_ID,
        llm_message_id=CONDUCTOR_MESSAGE_ID,
    )


def _final(text: str) -> FinalEvent:
    return FinalEvent(
        accumulated_content=text,
        sources=[],
        user_message_id=CONDUCTOR_MESSAGE_ID,
        llm_message_id=CONDUCTOR_MESSAGE_ID,
    )


class ScriptedAgent:
    """Stands in for the LLM agent; ``script`` yields its events."""

    def __init__(
        self,
        script: Callable[[str], AsyncIterator[Any]],
        resume=None,
        conversation_id: int | None = None,
    ):
        self.stream = script
        self._resume = resume
        self._conversation_id = conversation_id
        self.conversation_manager = SimpleNamespace(context_exhausted=False)

    def resume_with_approval(self, message_id, approved, **kwargs):
        return self._resume(approved)

    def get_conversation_id(self):
        return self._conversation_id


@override_settings(USE_AUTH0=False)
@pytest.mark.django_db(transaction=True)
class AgentTurnConcurrencyTests(WebsocketFixtureBaseTestCase):
    async def _connect(
        self, conversation: Conversation | None = None
    ) -> WebsocketCommunicator:
        query = {"corpus_id": to_global_id("CorpusType", self.corpus.id)}
        if conversation is not None:
            query["conversation_id"] = to_global_id("ConversationType", conversation.pk)
        socket = WebsocketCommunicator(
            self.application,
            f"ws/agent-chat/?{urlencode(query)}",
            subprotocols=[WS_AUTH_SUBPROTOCOL, self.token],
        )
        self.assertTrue((await socket.connect(timeout=10))[0])
        await self._receive(socket, "AUTH_OK")
        return socket

    async def _receive(self, socket: WebsocketCommunicator, kind: str) -> dict:
        while True:
            frame = await socket.receive_json_from(timeout=10)
            self.assertFalse((frame.get("data") or {}).get("error"), frame)
            if frame["type"] == kind:
                return frame

    def _use_agent(self, agent: ScriptedAgent | CoreAgentBase) -> None:
        async def build(**kwargs):
            return agent

        patcher = patch(f"{CONSUMER}.agents.for_corpus", side_effect=build)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _tasks_left(self, baseline: set[asyncio.Task]) -> set[asyncio.Task]:
        return asyncio.all_tasks() - baseline

    @override_settings(AUDIT_OPENS=True)
    async def test_what_a_question_opens_is_stored_after_the_answer(self) -> None:
        """The turn uses the same thread for the database, and must not wait for that."""
        order: list[str] = []
        stored = Event()

        async def answer(query):
            order.append("answer")
            yield _final("Yes.")

        def store(openings):
            if openings:
                order.append("store")
                stored.set()

        self._use_agent(ScriptedAgent(answer))
        with patch.object(Openings, "store", store):
            socket = await self._connect()
            for _ in range(2):
                # What came before, such as the connection, is through with that.
                await asyncio.to_thread(stored.wait, 10)
                stored.clear()
                await socket.send_json_to({"query": "Is it signed?"})
                await self._receive(socket, "ASYNC_FINISH")
            await socket.disconnect()
        self.assertEqual(order, ["store", *["answer", "store"] * 2])

    async def test_sub_agent_approval_reaches_the_turn_that_waits_for_it(self) -> None:
        """The decision is a later frame, so the turn must not block reading it.

        Sub-agents have no saved conversation, so the real one refuses to resume
        (see "Ephemeral sessions cannot resume" in docs/architecture/llms). The
        chat must report that and carry on, where it used to hang.
        """
        decisions: list[bool] = []

        await database_sync_to_async(AgentConfiguration.objects.create)(
            name="Filer",
            slug="filer",
            description="Files documents",
            scope="GLOBAL",
            is_active=True,
            is_public=True,
            creator=self.user,
        )

        async def ask_first(prompt):
            yield ApprovalNeededEvent(
                pending_tool_call={"name": "file_document", "arguments": {}},
                user_message_id=1,
                llm_message_id=1,
            )

        async def cannot_resume(approved):
            decisions.append(approved)
            raise ValueError("this agent has no persisted conversation")
            yield  # makes this an async generator, like the real method

        async def build(**kwargs):
            if kwargs.get("persist") is False:
                return ScriptedAgent(ask_first, resume=cannot_resume)
            delegate = kwargs["tools"][0]

            async def conductor(query):
                yield _content("Asking @filer. ")
                outcome = await delegate.function("File the lease")
                yield _final(outcome["result"])

            return ScriptedAgent(conductor)

        with patch(f"{CONSUMER}.agents.for_corpus", side_effect=build):
            socket = await self._connect()
            await socket.send_json_to({"query": "[Filer](/agents/filer) file it"})
            request = await self._receive(socket, "ASYNC_APPROVAL_NEEDED")
            self.assertEqual(request["data"]["requesting_agent"]["slug"], "filer")

            await socket.send_json_to(
                {
                    "approval_decision": True,
                    "llm_message_id": request["data"]["message_id"],
                    "approval_id": request["data"]["approval_id"],
                }
            )
            result = await self._receive(socket, "ASYNC_APPROVAL_RESULT")
            self.assertEqual(result["data"]["decision"], "approved")
            answer = await self._receive(socket, "ASYNC_FINISH")
            self.assertIn("no persisted conversation", answer["content"])
            self.assertEqual(decisions, [True])
            await socket.disconnect()

    async def test_parallel_delegates_prompt_one_at_a_time(self) -> None:
        """Both tools ask at once. Only the displayed request may get the reply."""
        agents = {}
        for slug in ("filer", "reader"):
            agent = await AgentConfiguration.objects.acreate(
                name=slug,
                slug=slug,
                description=slug,
                scope="GLOBAL",
                is_active=True,
                is_public=True,
                creator=self.user,
            )
            agents[agent.pk] = slug

        both_waiting = asyncio.Event()
        prompts = []

        async def ask(prompt):
            prompts.append(prompt)
            if len(prompts) == 2:
                both_waiting.set()
            yield ApprovalNeededEvent(
                pending_tool_call={"name": prompt, "arguments": {}},
                user_message_id=1,
                llm_message_id=1,
            )

        async def resume(approved):
            yield _final(str(approved))

        async def build(**kwargs):
            if kwargs.get("persist") is False:
                return ScriptedAgent(ask, resume=resume)

            async def conductor(query):
                yield _content("Delegating")
                results = await asyncio.gather(
                    *(tool.function(tool.name) for tool in kwargs["tools"])
                )
                yield _final(str([result["result"] for result in results]))

            return ScriptedAgent(conductor)

        with (
            patch(f"{CONSUMER}.agents.for_corpus", side_effect=build),
            patch(f"{CONSUMER}.AGENT_MAX_PENDING_TURNS", 0),
        ):
            socket = await self._connect()
            try:
                await socket.send_json_to(
                    {"query": "[Filer](/agents/filer) [Reader](/agents/reader) help"}
                )
                await asyncio.wait_for(both_waiting.wait(), 10)
                decisions = {}
                for approved in (True, False):
                    request = (await self._receive(socket, "ASYNC_APPROVAL_NEEDED"))[
                        "data"
                    ]
                    slug = request["requesting_agent"]["slug"]
                    decisions[slug] = str(approved)
                    await socket.send_json_to(
                        {
                            "llm_message_id": request["message_id"],
                            "approval_id": request["approval_id"],
                            "approval_decision": approved,
                        }
                    )
                    # A second prompt here would replace the first in the UI.
                    result = await socket.receive_json_from(timeout=10)
                    self.assertEqual(result["type"], "ASYNC_APPROVAL_RESULT")
                    self.assertEqual(
                        agents[result["data"]["requesting_agent_id"]], slug
                    )
                answer = await self._receive(socket, "ASYNC_FINISH")
                self.assertEqual(
                    answer["content"], str([decisions["filer"], decisions["reader"]])
                )
            finally:
                await socket.disconnect(timeout=10)

    @override_settings(RATELIMIT_DISABLE=False)
    async def test_rate_limit_checked_while_first_turn_is_busy(self) -> None:
        finish = asyncio.Event()

        async def script(query):
            yield _content("Working")
            await finish.wait()
            yield _final(query)

        self._use_agent(ScriptedAgent(script))
        with (
            patch.object(RateLimits, "AI_QUERY", "1/h"),
            patch(f"{CONSUMER}.AGENT_MAX_PENDING_TURNS", 20),
        ):
            socket = await self._connect()
            try:
                await socket.send_json_to({"query": "slow"})
                await self._receive(socket, "ASYNC_CONTENT")
                # Even the highest user tier has a 10x multiplier.
                for number in range(11):
                    await socket.send_json_to({"query": str(number)})
                await self._receive(socket, "RATE_LIMITED")
            finally:
                finish.set()
                await socket.disconnect(timeout=10)

    async def test_full_queue_rejects_overflow_but_accepts_auth(self) -> None:
        finish = asyncio.Event()
        answered = []

        async def script(query):
            answered.append(query)
            yield _content("Working")
            await finish.wait()
            yield _final(query)

        self._use_agent(ScriptedAgent(script))
        with patch(f"{CONSUMER}.AGENT_MAX_PENDING_TURNS", 1):
            socket = await self._connect()
            try:
                await socket.send_json_to({"query": "slow"})
                await self._receive(socket, "ASYNC_CONTENT")
                await socket.send_json_to({"query": "queued"})
                await socket.send_json_to({"query": "overflow"})
                await self._receive(socket, "RATE_LIMITED")
                await socket.send_json_to({"type": "AUTH", "token": self.token})
                self.assertTrue((await self._receive(socket, "AUTH_OK"))["refreshed"])
                finish.set()
                await self._receive(socket, "ASYNC_FINISH")
                await self._receive(socket, "ASYNC_FINISH")
            finally:
                finish.set()
                await socket.disconnect(timeout=10)
        self.assertEqual(answered, ["slow", "queued"])

    async def test_token_refresh_is_answered_during_a_turn(self) -> None:
        finish = asyncio.Event()

        async def script(query):
            yield _content("Working")
            await finish.wait()
            yield _final("Done")

        self._use_agent(ScriptedAgent(script))
        socket = await self._connect()
        await socket.send_json_to({"query": "Summarize"})
        await self._receive(socket, "ASYNC_CONTENT")

        await socket.send_json_to({"type": "AUTH", "token": self.token})
        self.assertTrue((await self._receive(socket, "AUTH_OK"))["refreshed"])

        finish.set()
        await self._receive(socket, "ASYNC_FINISH")
        await socket.disconnect()

    async def test_queries_are_answered_one_at_a_time_in_order(self) -> None:
        running = 0
        most_running = 0

        async def script(query):
            nonlocal running, most_running
            running += 1
            most_running = max(most_running, running)
            yield _content(query)
            await asyncio.sleep(0.05)
            running -= 1
            yield _final(query)

        self._use_agent(ScriptedAgent(script))
        socket = await self._connect()
        queries = ["first", "second", "third"]
        for query in queries:
            await socket.send_json_to({"query": query})

        answers = [
            (await self._receive(socket, "ASYNC_FINISH"))["content"] for _ in queries
        ]
        self.assertEqual(answers, queries)
        self.assertEqual(most_running, 1)
        await socket.disconnect()

    async def test_queued_query_is_authorized_again_before_it_runs(self) -> None:
        """Access may be revoked while a query waits for the turn ahead of it."""
        finish = asyncio.Event()
        both_accepted = asyncio.Event()
        answered: list[str] = []
        run_turn = UnifiedAgentConsumer._run_turn
        accepted = 0

        async def script(query):
            answered.append(query)
            yield _content("Working")
            await finish.wait()
            yield _final("Done")

        async def count_then_run(consumer, turn):
            nonlocal accepted
            accepted += 1
            if accepted == 2:
                both_accepted.set()
            await run_turn(consumer, turn)

        self._use_agent(ScriptedAgent(script))
        with patch.object(UnifiedAgentConsumer, "_run_turn", count_then_run):
            socket = await self._connect()
            await socket.send_json_to({"query": "allowed"})
            await socket.send_json_to({"query": "too late"})
            await asyncio.wait_for(both_accepted.wait(), 10)
            await database_sync_to_async(User.objects.filter(pk=self.user.pk).update)(
                is_active=False
            )
            finish.set()

            failure = await self._receive(socket, "AUTH_FAILED")
            self.assertEqual(failure["reason"], "INVALID")
            await socket.disconnect()
        self.assertEqual(answered, ["allowed"])

    async def test_turn_may_finish_shortly_after_the_client_leaves(self) -> None:
        """A page reload must not throw away an answer that is nearly done."""
        finish = asyncio.Event()
        outcome: list[str] = []

        async def script(query):
            yield _content("Working")
            await finish.wait()
            outcome.append("saved")
            yield _final("Done")

        self._use_agent(ScriptedAgent(script))
        baseline = asyncio.all_tasks()
        socket = await self._connect()
        await socket.send_json_to({"query": "Summarize"})
        await self._receive(socket, "ASYNC_CONTENT")

        asyncio.get_running_loop().call_later(0.2, finish.set)
        await socket.disconnect(timeout=5)

        self.assertEqual(outcome, ["saved"])
        self.assertEqual(self._tasks_left(baseline), set())

    async def test_turn_that_outlasts_the_grace_period_is_cancelled(self) -> None:
        cancelled = asyncio.Event()

        async def script(query):
            yield _content("Working")
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        self._use_agent(ScriptedAgent(script))
        baseline = asyncio.all_tasks()
        with patch(f"{CONSUMER}.AGENT_TURN_DISCONNECT_GRACE_SECONDS", 0.1):
            socket = await self._connect()
            await socket.send_json_to({"query": "Summarize"})
            await self._receive(socket, "ASYNC_CONTENT")
            await socket.disconnect(timeout=5)

        self.assertTrue(cancelled.is_set())
        self.assertEqual(self._tasks_left(baseline), set())

    async def test_cancelled_turn_before_and_after_checkpoint(self) -> None:
        """Use real message persistence with only the model stream scripted."""

        class SlowAgent(CoreAgentBase):
            async def _stream_raw(self, message, **kwargs):
                for _ in range(int(message)):
                    yield ContentEvent(content="token")
                await asyncio.Event().wait()

        conversation = await Conversation.objects.acreate(
            creator=self.user, chat_with_corpus=self.corpus, title="Interrupted"
        )
        config = AgentConfig(user_id=self.user.pk, stream_update_freq=2)
        manager = CoreConversationManager(conversation, self.user.pk, config)
        self._use_agent(SlowAgent(config, manager))
        with patch(f"{CONSUMER}.AGENT_TURN_DISCONNECT_GRACE_SECONDS", 0.1):
            for count in (1, 2):
                socket = await self._connect()
                await socket.send_json_to({"query": str(count)})
                for _ in range(count):
                    frame = await self._receive(socket, "ASYNC_CONTENT")
                message = await ChatMessage.objects.aget(pk=frame["data"]["message_id"])
                self.assertEqual(message.state, MessageState.IN_PROGRESS)
                if count == 2:
                    self.assertEqual(message.content, "tokentoken")
                await socket.disconnect(timeout=5)
                await message.arefresh_from_db()
                self.assertEqual(message.state, MessageState.CANCELLED)
                assert message.data is not None
                self.assertEqual(message.data["state"], MessageState.CANCELLED)
                self.assertIn("cancelled_at", message.data)

    async def test_nothing_survives_a_connection_the_server_cancels(self) -> None:
        """Daphne cancels a slow connection without ever calling disconnect()."""

        async def script(query):
            yield _content("Working")
            await asyncio.Event().wait()

        self._use_agent(ScriptedAgent(script))
        baseline = asyncio.all_tasks()
        with patch.object(UnifiedAgentConsumer, "disconnect") as disconnect:
            socket = await self._connect()
            await socket.send_json_to({"query": "Summarize"})
            await self._receive(socket, "ASYNC_CONTENT")
            socket.future.cancel()
            await asyncio.gather(socket.future, return_exceptions=True)

        disconnect.assert_not_called()
        self.assertEqual(self._tasks_left(baseline), set())

    async def _create_filer(self) -> None:
        await AgentConfiguration.objects.acreate(
            name="Filer",
            slug="filer",
            description="Files documents",
            scope="GLOBAL",
            is_active=True,
            is_public=True,
            creator=self.user,
        )

    async def test_waiting_approvals_are_dropped_when_the_client_leaves(self) -> None:
        """The second request must not be shown, or wait, once nobody can answer."""
        await self._create_filer()
        both_asked = asyncio.Event()
        asked = 0

        async def ask(prompt):
            nonlocal asked
            asked += 1
            if asked == 2:
                both_asked.set()
            yield ApprovalNeededEvent(
                pending_tool_call={"name": prompt, "arguments": {}},
                user_message_id=1,
                llm_message_id=1,
            )

        async def build(**kwargs):
            if kwargs.get("persist") is False:
                return ScriptedAgent(ask)
            delegate = kwargs["tools"][0]

            async def conductor(query):
                yield _content("Asking twice")
                await asyncio.gather(delegate.function("a"), delegate.function("b"))
                yield _final("Unreachable")

            return ScriptedAgent(conductor)

        baseline = asyncio.all_tasks()
        with patch(f"{CONSUMER}.agents.for_corpus", side_effect=build):
            socket = await self._connect()
            await socket.send_json_to({"query": "[Filer](/agents/filer) file both"})
            await self._receive(socket, "ASYNC_APPROVAL_NEEDED")
            await asyncio.wait_for(both_asked.wait(), 10)
            await socket.disconnect(timeout=5)

        self.assertTrue(await socket.receive_nothing())
        self.assertEqual(self._tasks_left(baseline), set())

    async def test_decision_for_another_message_is_not_applied(self) -> None:
        """Approving some other message must not approve the tool that waits."""
        await self._create_filer()
        decisions: list[bool] = []

        async def ask(prompt):
            yield ApprovalNeededEvent(
                pending_tool_call={"name": "file_document", "arguments": {}},
                user_message_id=1,
                llm_message_id=1,
            )

        async def resume(approved):
            decisions.append(approved)
            yield _final("Not filed")

        async def resume_conductor(approved):
            yield _final("Resumed the other message")

        async def build(**kwargs):
            if kwargs.get("persist") is False:
                return ScriptedAgent(ask, resume=resume)
            delegate = kwargs["tools"][0]

            async def conductor(query):
                yield _content("Asking")
                yield _final((await delegate.function("File it"))["result"])

            return ScriptedAgent(conductor, resume=resume_conductor)

        with patch(f"{CONSUMER}.agents.for_corpus", side_effect=build):
            socket = await self._connect()
            await socket.send_json_to({"query": "[Filer](/agents/filer) file it"})
            request = await self._receive(socket, "ASYNC_APPROVAL_NEEDED")
            message_id = request["data"]["message_id"]
            prompt = request["data"]["approval_id"]
            for decided_id, prompt_id, approved in (
                (message_id + 1, None, True),
                (message_id, prompt, False),
            ):
                await socket.send_json_to(
                    {
                        "approval_decision": approved,
                        "llm_message_id": decided_id,
                        "approval_id": prompt_id,
                    }
                )
            result = await self._receive(socket, "ASYNC_APPROVAL_RESULT")
            self.assertEqual(result["data"]["message_id"], message_id)
            self.assertEqual(result["data"]["decision"], "rejected")
            answer = await self._receive(socket, "ASYNC_FINISH")
            self.assertEqual(answer["content"], "Not filed")
            await self._receive(socket, "ASYNC_FINISH")
            await socket.disconnect(timeout=5)
        self.assertEqual(decisions, [False])

    async def test_queued_question_is_dropped_when_the_client_leaves(self) -> None:
        """Only the running turn gets the grace period."""
        finish = asyncio.Event()
        answered: list[str] = []

        async def script(query):
            answered.append(query)
            yield _content("Working")
            await finish.wait()
            yield _final("Done")

        self._use_agent(ScriptedAgent(script))
        socket = await self._connect()
        await socket.send_json_to({"query": "running"})
        await self._receive(socket, "ASYNC_CONTENT")
        await socket.send_json_to({"query": "queued"})
        asyncio.get_running_loop().call_later(0.2, finish.set)
        await socket.disconnect(timeout=5)
        self.assertEqual(answered, ["running"])

    async def test_answer_stops_when_the_socket_cannot_be_written_to(self) -> None:
        """Do not keep paying for an answer that can no longer be delivered."""
        for resuming in (False, True):
            with self.subTest(resuming=resuming):
                socket_broken = asyncio.Event()
                stopped = asyncio.Event()

                async def endless(_):
                    try:
                        yield _content("Working")
                        await socket_broken.wait()
                        while True:
                            yield _content("more")
                            await asyncio.sleep(0)
                    finally:
                        stopped.set()

                async def short(_):
                    yield _final("Needs approval")

                self._use_agent(
                    ScriptedAgent(short if resuming else endless, resume=endless)
                )
                socket = await self._connect()
                await socket.send_json_to({"query": "Summarize"})
                if resuming:
                    await self._receive(socket, "ASYNC_FINISH")
                    await socket.send_json_to(
                        {"approval_decision": True, "llm_message_id": 1}
                    )
                await self._receive(socket, "ASYNC_CONTENT")
                with patch.object(
                    UnifiedAgentConsumer, "send_standard_message", side_effect=OSError
                ):
                    socket_broken.set()
                    await asyncio.wait_for(stopped.wait(), 10)
                await socket.disconnect(timeout=5)

    async def test_a_thread_locked_between_two_turns_is_left_alone(self) -> None:
        """The agent is kept between turns, so building it again is no check."""
        asked: list[Any] = []

        async def script(query):
            asked.append(query)
            yield _final("Rent is 10")

        thread = await Conversation.objects.acreate(
            title="Rent",
            chat_with_corpus=self.corpus,
            conversation_type="thread",
            creator=self.user,
        )
        self._use_agent(ScriptedAgent(script, script, thread.pk))
        socket = await self._connect(thread)
        await socket.send_json_to({"query": "What is the rent?"})
        await self._receive(socket, "ASYNC_FINISH")

        await Conversation.objects.filter(pk=thread.pk).aupdate(is_locked=True)
        for frame in (
            {"query": "And the term?"},
            {"approval_decision": True, "llm_message_id": 1},
        ):
            await socket.send_json_to(frame)
            reply = await socket.receive_json_from(timeout=10)
            self.assertEqual(reply["data"]["error"], "This thread is locked")
        self.assertEqual(asked, ["What is the rent?"])
        await socket.disconnect(timeout=5)

    async def test_blank_question_gets_a_reply(self) -> None:
        socket = await self._connect()
        await socket.send_json_to({"query": "   "})
        reply = await self._receive(socket, "SYNC_CONTENT")
        self.assertEqual(reply["content"], "No query provided.")
        await socket.disconnect(timeout=5)

    async def test_malformed_frame_does_not_stop_the_socket(self) -> None:
        async def script(query):
            yield _final("Still here")

        self._use_agent(ScriptedAgent(script))
        socket = await self._connect()
        await socket.send_to("{not json")
        error = json.loads(await socket.receive_from(timeout=10))
        self.assertEqual(error["data"]["error"], "Malformed JSON payload.")

        # Valid JSON can also fail during admission or in a background turn.
        # Both paths must return an error and keep the socket usable.
        for payload in (None, {"query": None}):
            await socket.send_json_to(payload)
            error = await socket.receive_json_from(timeout=10)
            self.assertEqual(error["type"], "SYNC_CONTENT")
            self.assertTrue(error["data"]["error"])

        await socket.send_json_to({"query": "Hello"})
        await self._receive(socket, "ASYNC_FINISH")
        await socket.disconnect()

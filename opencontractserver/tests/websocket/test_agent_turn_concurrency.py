"""Agent turns run in the background of the socket's message loop.

These tests drive ``config.asgi.application`` with real frames, so Channels'
own dispatch loop decides when each frame is read. Only the agent is scripted.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from urllib.parse import quote

import pytest
from channels.db import database_sync_to_async
from channels.testing import WebsocketCommunicator
from django.test import override_settings

from config.websocket.consumers.unified_agent_conversation import UnifiedAgentConsumer
from config.websocket.middleware import WS_AUTH_SUBPROTOCOL
from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.llms.agents.core_agents import (
    ApprovalNeededEvent,
    ContentEvent,
    FinalEvent,
)
from opencontractserver.tests.base import WebsocketFixtureBaseTestCase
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

    def __init__(self, script: Callable[[str], AsyncIterator[Any]], resume=None):
        self.stream = script
        self._resume = resume
        self.conversation_manager = SimpleNamespace(context_exhausted=False)

    def resume_with_approval(self, message_id, approved, **kwargs):
        return self._resume(approved)

    def get_conversation_id(self):
        return None


@override_settings(USE_AUTH0=False)
@pytest.mark.django_db(transaction=True)
class AgentTurnConcurrencyTests(WebsocketFixtureBaseTestCase):
    async def _connect(self) -> WebsocketCommunicator:
        corpus = quote(to_global_id("CorpusType", self.corpus.id))
        socket = WebsocketCommunicator(
            self.application,
            f"ws/agent-chat/?corpus_id={corpus}",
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

    def _use_agent(self, agent: ScriptedAgent) -> None:
        async def build(**kwargs):
            return agent

        patcher = patch(f"{CONSUMER}.agents.for_corpus", side_effect=build)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _tasks_left(self, baseline: set[asyncio.Task]) -> set[asyncio.Task]:
        return asyncio.all_tasks() - baseline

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
                }
            )
            result = await self._receive(socket, "ASYNC_APPROVAL_RESULT")
            self.assertEqual(result["data"]["decision"], "approved")
            answer = await self._receive(socket, "ASYNC_FINISH")
            self.assertIn("no persisted conversation", answer["content"])
            self.assertEqual(decisions, [True])
            await socket.disconnect()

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

    async def test_malformed_frame_does_not_stop_the_socket(self) -> None:
        async def script(query):
            yield _final("Still here")

        self._use_agent(ScriptedAgent(script))
        socket = await self._connect()
        await socket.send_to("{not json")
        error = json.loads(await socket.receive_from(timeout=10))
        self.assertEqual(error["data"]["error"], "Malformed JSON payload.")

        await socket.send_json_to({"query": "Hello"})
        await self._receive(socket, "ASYNC_FINISH")
        await socket.disconnect()

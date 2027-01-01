"""The agent of a chat socket stays the one that its user may have.

These tests drive ``config.asgi.application`` with real frames. Only the agent is
scripted, and ``self.built`` has what each one was built with.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch
from urllib.parse import urlencode

import pytest
from channels.db import database_sync_to_async
from django.test import override_settings

from config.websocket.consumers.unified_agent_conversation import UnifiedAgentConsumer
from config.websocket.middleware import WS_AUTH_SUBPROTOCOL, WS_CLOSE_PERMISSION_DENIED
from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.conversations.models import Conversation
from opencontractserver.corpuses.models import Corpus
from opencontractserver.llms.agents.core_agents import (
    AgentConfig,
    ApprovalNeededEvent,
    CoreConversationManager,
    FinalEvent,
)
from opencontractserver.tests.base import WebsocketFixtureBaseTestCase
from opencontractserver.tests.websocket.test_agent_turn_concurrency import (
    CONSUMER,
    ScriptedAgent,
)
from opencontractserver.tests.websocket_communicator import WebsocketCommunicator
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user


@override_settings(USE_AUTH0=False)
@pytest.mark.django_db(transaction=True)
class AgentSocketBindingTests(WebsocketFixtureBaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.chat = Conversation.objects.create(
            creator=self.user, chat_with_corpus=self.corpus, conversation_type="chat"
        )
        self.built: list[dict[str, Any]] = []
        self.failures = 0
        patcher = patch(f"{CONSUMER}.agents.for_corpus", side_effect=self.build)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def build(self, **kwargs: Any) -> ScriptedAgent:
        if self.failures:
            self.failures -= 1
            raise RuntimeError("no model")
        self.built.append(kwargs)
        number = len(self.built)

        def event(kind, **fields):
            return kind(user_message_id=1, llm_message_id=1, **fields)

        async def answer(query):
            if query.endswith("Edit it"):
                call = {"name": "edit", "arguments": {}}
                yield event(ApprovalNeededEvent, pending_tool_call=call)
            else:
                yield event(FinalEvent, accumulated_content=f"Agent {number}")

        async def resume(approved):
            yield event(FinalEvent, accumulated_content=f"Agent {number} edits")

        agent = ScriptedAgent(answer, resume, conversation_id=self.chat.pk)
        if kwargs["user_id"] is None:
            agent = ScriptedAgent(answer, resume)
            manager: Any = CoreConversationManager(None, None, AgentConfig())
            agent.conversation_manager = manager
        return agent

    def agent(self, slug: str, **fields: Any) -> AgentConfiguration:
        return AgentConfiguration.objects.create(
            name=slug,
            slug=slug,
            scope="CORPUS",
            creator=self.user,
            system_instructions=slug,
            system_instructions_mode="EXTEND",
            **{"corpus": self.corpus, **fields},
        )

    async def connect(
        self, agent: AgentConfiguration | None = None
    ) -> tuple[WebsocketCommunicator, bool]:
        query = {
            "corpus_id": to_global_id("CorpusType", self.corpus.pk),
            "conversation_id": to_global_id("ConversationType", self.chat.pk),
        }
        if agent is not None:
            query["agent_id"] = to_global_id("AgentConfigurationType", agent.pk)
        socket = WebsocketCommunicator(
            self.application,
            f"ws/agent-chat/?{urlencode(query)}",
            subprotocols=[WS_AUTH_SUBPROTOCOL, self.token],
        )
        connected, _ = await socket.connect(timeout=10)
        if connected:
            await socket.receive_json_from(timeout=10)  # AUTH_OK
        return socket, connected

    async def ask(self, socket: WebsocketCommunicator, frame: Any = "Hi") -> dict:
        """The last frame of the answer to a question, or to another frame."""
        await socket.send_json_to({"query": frame} if isinstance(frame, str) else frame)
        while True:
            answer = await socket.receive_json_from(timeout=10)
            if answer["type"] not in ("ASYNC_START", "ASYNC_RESUME"):
                return answer

    def share(self, rights: list[PermissionTypes]) -> None:
        friend, _ = User.objects.get_or_create(username="friend")
        set_permissions_for_obj_to_user(friend, self.chat, rights)

    def personal_memory(self) -> list[bool]:
        return [kwargs["personal_memory"] for kwargs in self.built]

    async def test_a_shared_chat_gets_an_agent_without_personal_memory(self) -> None:
        share = database_sync_to_async(self.share)
        socket, _ = await self.connect()
        for rights, expected in (
            ([], [True]),
            ([PermissionTypes.READ], [True, False]),
            ([], [True, False, True]),
        ):
            await share(rights)
            for _ in range(2):  # The second turn keeps the agent.
                answer = await self.ask(socket)
                self.assertEqual(answer["content"], f"Agent {len(expected)}")
                self.assertEqual(self.personal_memory(), expected)
        await socket.disconnect()

    async def test_a_resumed_turn_asks_as_well(self) -> None:
        socket, _ = await self.connect()
        waiting = await self.ask(socket, "Edit it")
        self.assertEqual(waiting["type"], "ASYNC_APPROVAL_NEEDED")
        await database_sync_to_async(self.share)([PermissionTypes.READ])
        answer = await self.ask(
            socket, {"approval_decision": True, "llm_message_id": 1}
        )
        self.assertEqual(answer["content"], "Agent 2 edits")
        self.assertEqual(self.personal_memory(), [True, False])
        await socket.disconnect()

    async def test_a_picked_agent_has_to_belong_to_the_corpus(self) -> None:
        def agents():
            other = Corpus.objects.create(title="Other", creator=self.user)
            yield self.agent("clerk"), True
            yield self.agent("visitor", corpus=other), False
            yield self.agent("retired", is_active=False), False

        for agent, usable in await database_sync_to_async(lambda: list(agents()))():
            with self.subTest(agent=agent.slug):
                socket, connected = await self.connect(agent)
                self.assertIs(connected, usable)
                await socket.disconnect()

    async def test_the_session_ends_with_the_agent_that_was_picked(self) -> None:
        def move(agent):
            other = Corpus.objects.create(title="Other", creator=self.user)
            AgentConfiguration.objects.filter(pk=agent.pk).update(corpus=other)

        def switch_off(agent):
            AgentConfiguration.objects.filter(pk=agent.pk).update(is_active=False)

        for change in (move, switch_off):
            with self.subTest(change=change.__name__):
                agent = await database_sync_to_async(self.agent)(change.__name__)
                socket, _ = await self.connect(agent)
                answer = await self.ask(socket)
                self.assertEqual(answer["type"], "ASYNC_FINISH")
                self.assertEqual(self.built[-1]["extra_system_context"], agent.slug)

                turns = len(self.built)
                await database_sync_to_async(change)(agent)
                answer = await self.ask(socket)
                self.assertEqual(
                    answer, {"type": "AUTH_FAILED", "reason": "PERMISSION_REVOKED"}
                )
                closed = await socket.receive_output(timeout=10)
                self.assertEqual(closed["code"], WS_CLOSE_PERMISSION_DENIED)
                self.assertEqual(len(self.built), turns)
                await socket.disconnect()

    async def test_the_next_default_agent_takes_over(self) -> None:
        def set_up():
            agent = self.agent("clerk")
            self.corpus.default_agent = agent
            self.corpus.save()

        def switch_off(slug):
            AgentConfiguration.objects.filter(slug=slug).update(is_active=False)

        await database_sync_to_async(set_up)()
        socket, _ = await self.connect()
        await self.ask(socket)
        self.assertEqual(self.built[-1]["extra_system_context"], "clerk")

        await database_sync_to_async(switch_off)("clerk")
        for _ in range(2):
            self.assertEqual((await self.ask(socket))["content"], "Agent 2")
        self.assertNotIn("extra_system_context", self.built[-1])

        await database_sync_to_async(switch_off)("default-corpus-agent")
        answer = await self.ask(socket)
        self.assertEqual(
            answer["data"]["error"], "No agent is available for this chat."
        )
        self.assertEqual(len(self.built), 2)
        await socket.disconnect()

    async def test_a_default_agent_has_to_belong_to_the_corpus(self) -> None:
        def set_up():
            self.corpus.default_agent = self.agent("clerk")
            self.corpus.save()
            other = Corpus.objects.create(title="Other", creator=self.user)
            AgentConfiguration.objects.filter(slug="clerk").update(corpus=other)

        await database_sync_to_async(set_up)()
        socket, _ = await self.connect()
        self.assertEqual((await self.ask(socket))["content"], "Agent 1")
        self.assertNotIn("extra_system_context", self.built[-1])
        await socket.disconnect()

    async def test_an_agent_that_could_not_be_replaced_does_not_answer(self) -> None:
        def set_up():
            self.corpus.default_agent = self.agent("clerk")
            self.corpus.save()

        def switch_off():
            AgentConfiguration.objects.filter(slug="clerk").update(is_active=False)

        await database_sync_to_async(set_up)()
        socket, _ = await self.connect()
        self.assertEqual((await self.ask(socket))["content"], "Agent 1")
        await database_sync_to_async(switch_off)()
        self.failures = 2
        for _ in range(2):
            self.assertIn("no model", (await self.ask(socket))["data"]["error"])
        self.assertEqual((await self.ask(socket))["content"], "Agent 2")
        self.assertNotIn("extra_system_context", self.built[-1])
        await socket.disconnect()

    async def test_a_resumed_turn_keeps_the_agents_that_it_mentioned(self) -> None:
        def names(kwargs):
            return [tool.name for tool in kwargs.get("tools", ())]

        await database_sync_to_async(self.agent)("filer")
        socket, _ = await self.connect()
        waiting = await self.ask(socket, "[Filer](/agents/filer) Edit it")
        self.assertEqual(waiting["type"], "ASYNC_APPROVAL_NEEDED")
        await database_sync_to_async(self.share)([PermissionTypes.READ])
        decision = {"approval_decision": True, "llm_message_id": 1}
        self.assertEqual((await self.ask(socket, decision))["content"], "Agent 2 edits")
        # The next question is another turn.
        self.assertEqual((await self.ask(socket))["content"], "Agent 3")
        self.assertEqual(
            [names(kwargs) for kwargs in self.built],
            [["delegate_to_filer"], ["delegate_to_filer"], []],
        )
        await socket.disconnect()

    async def test_an_anonymous_chat_goes_on_with_the_next_agent(self) -> None:
        def visitor():
            Corpus.objects.filter(pk=self.corpus.pk).update(is_public=True)
            consumer = UnifiedAgentConsumer()
            consumer.corpus = Corpus.objects.get(pk=self.corpus.pk)
            consumer.corpus_id = self.corpus.pk
            return consumer

        consumer = await database_sync_to_async(visitor)()
        await consumer._initialize_agent()
        before = consumer.agent.conversation_manager
        await before.store_user_message("How much is the rent?")
        await consumer._initialize_agent()
        manager = consumer.agent.conversation_manager
        self.assertIsNot(manager, before)
        (message,) = await manager.get_conversation_messages()
        self.assertEqual(message.content, "How much is the rent?")
        self.assertEqual(
            await manager.store_user_message("And the term?"), message.id + 1
        )

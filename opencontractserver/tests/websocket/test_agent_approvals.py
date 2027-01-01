"""An agent in a chat asks for an approval, and somebody answers.

The agents are real, with a scripted model.
"""

from __future__ import annotations

import json
from itertools import count
from unittest.mock import patch
from urllib.parse import urlencode

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from channels.db import database_sync_to_async
from django.db import connection
from django.test import override_settings
from pydantic_ai.messages import ToolReturnPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from config.websocket.consumers.unified_agent_conversation import UnifiedAgentConsumer
from config.websocket.middleware import WS_AUTH_SUBPROTOCOL
from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.annotations.models import Note
from opencontractserver.constants.conversations import (
    REQUEST_CLOSED_TEXT,
    WS_ERROR_REQUEST_CLOSED,
)
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
)
from opencontractserver.conversations.services import ConversationService
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.llms.agents.core_agents import MessageState
from opencontractserver.llms.tools.tool_registry import TOOLS_REQUIRING_APPROVAL
from opencontractserver.tasks.agent_tasks import generate_agent_response
from opencontractserver.tests.base import WebsocketFixtureBaseTestCase
from opencontractserver.tests.websocket_communicator import WebsocketCommunicator
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id

MODEL = "opencontractserver.llms.agents.pydantic_ai_agents.abuild_agent_model"
# A tool that always asks.
TOOL = "update_corpus_description"
VERSIONS = count(1)


QUESTION = "Describe this corpus"
# One that asks only if an agent marks it.
READ_TOOL = "list_documents"
LIST = "List the documents"
HELPER = "delegate_to_lister"


async def scripted_model(messages, info):
    """Calls a tool when it gets a question, and says so afterwards."""
    asked = getattr(messages[-1].parts[-1], "content", None)
    offered = {tool.name for tool in info.function_tools}
    if asked == QUESTION:
        version = {"new_content": f"Leases, version {next(VERSIONS)}"}
        yield {0: DeltaToolCall(TOOL, json.dumps(version), tool_call_id="call")}
    elif asked == LIST:
        yield {0: DeltaToolCall(READ_TOOL, "{}", tool_call_id="call")}
    elif HELPER in offered and LIST in str(asked):
        yield {0: DeltaToolCall(HELPER, json.dumps({"prompt": LIST, "pin": True}))}
    else:
        yield "It is done"


@override_settings(USE_AUTH0=False)
@pytest.mark.django_db(transaction=True)
@pytest.mark.serial
class AgentApprovalCase(WebsocketFixtureBaseTestCase):
    def setUp(self):
        super().setUp()
        for target, options in (
            (
                MODEL,
                {"return_value": FunctionModel(stream_function=scripted_model)},
            ),
            (
                f"{UnifiedAgentConsumer.__module__}.UnifiedAgentConsumer"
                "._generate_conversation_title",
                {"return_value": "Leases"},
            ),
        ):
            self.enterContext(patch(target, **options))
        self.before = self.corpus.description
        self.subprotocols = [WS_AUTH_SUBPROTOCOL, self.token]

    async def connect(
        self, conversation=None, corpus=None, *, without_corpus=False, **query
    ) -> WebsocketCommunicator:
        if not without_corpus:
            query["corpus_id"] = (corpus or self.corpus).pk
        self.prompt = None
        if conversation is not None:
            query["conversation_id"] = to_global_id("ConversationType", conversation.pk)
        socket = WebsocketCommunicator(
            self.application,
            f"ws/agent-chat/?{urlencode(query)}",
            subprotocols=self.subprotocols,
        )
        self.assertTrue((await socket.connect(timeout=10))[0])
        await self.receive(socket, "AUTH_OK")
        return socket

    async def receive(self, socket, *kinds: str) -> dict:
        while True:
            frame = await socket.receive_json_from(timeout=10)
            if frame["type"] in kinds or (frame.get("data") or {}).get("error"):
                self.assertIn(frame["type"], kinds, frame)
                return frame

    async def asked(self, socket, query=QUESTION, tool=TOOL) -> int:
        """Ask a question, and get the ID of the request for approval."""
        await socket.send_json_to({"query": query})
        frame = await self.receive(socket, "ASYNC_APPROVAL_NEEDED")
        call = frame["data"]["pending_tool_call"]
        self.assertEqual(call["name"], tool)
        self.shown = call["arguments"].get("new_content")
        self.prompt = frame["data"].get("approval_id")
        return frame["data"]["message_id"]

    async def answer(self, socket, request, approved=True) -> dict:
        await socket.send_json_to(
            {
                "approval_decision": approved,
                "llm_message_id": request,
                "approval_id": self.prompt,
            }
        )
        return await self.receive(socket, "ASYNC_APPROVAL_RESULT", "ASYNC_ERROR")


class ApprovalsAfterReconnectingTests(AgentApprovalCase):
    """The answer comes over another connection than the request."""

    async def assert_closed(self, socket, request):
        frame = await self.answer(socket, request)
        self.assertEqual(frame["type"], "ASYNC_ERROR")
        self.assertEqual(frame["data"]["error"], REQUEST_CLOSED_TEXT)
        self.assertEqual(frame["data"]["error_type"], WS_ERROR_REQUEST_CLOSED)
        self.assertEqual(await self.description(), self.before)

    @database_sync_to_async
    def description(self) -> str:
        return Corpus.objects.get(pk=self.corpus.pk).description

    async def test_the_next_connection_goes_on_with_the_chat(self) -> None:
        """It names the chat or, as in one that had just begun, does not know it."""
        for knows_the_chat in (True, False):
            with self.subTest(knows_the_chat=knows_the_chat):
                first = await self.connect()
                request = await self.asked(first)
                await first.disconnect(timeout=5)
                message = await ChatMessage.objects.select_related("conversation").aget(
                    pk=request
                )
                chats = await Conversation.objects.acount()

                second = await self.connect(
                    message.conversation if knows_the_chat else None
                )
                frame = await self.answer(second, request)
                self.assertEqual(frame["type"], "ASYNC_APPROVAL_RESULT", frame)
                self.assertEqual(frame["data"]["decision"], "approved")
                finish = await self.receive(second, "ASYNC_FINISH")
                self.assertEqual(finish["content"], "It is done")
                self.assertIsNone(finish["data"]["approval_decision"])
                self.assertIn(self.shown, await self.description())

                # The next question belongs to the same chat.
                await second.send_json_to({"query": "Thanks"})
                await self.receive(second, "ASYNC_FINISH")
                await second.disconnect(timeout=5)
                self.assertEqual(await Conversation.objects.acount(), chats)
                last = await ChatMessage.objects.alatest("pk")
                self.assertEqual(last.conversation_id, message.conversation_id)

    async def test_the_id_that_the_history_shows(self) -> None:
        first = await self.connect()
        request = await self.asked(first)
        await first.disconnect(timeout=5)
        second = await self.connect()
        frame = await self.answer(
            second, to_global_id("MessageType", request), approved=False
        )
        self.assertEqual(
            frame["data"],
            {**frame["data"], "message_id": request, "decision": "rejected"},
        )
        finish = (await self.receive(second, "ASYNC_FINISH"))["data"]
        self.assertEqual(finish["message_id"], request)
        self.assertEqual(finish["approval_decision"], "rejected")
        await second.disconnect(timeout=5)
        self.assertEqual(await self.description(), self.before)

    async def test_what_another_connection_decided(self) -> None:
        """Both tabs show the same request, and the slower one hears the outcome."""
        first = await self.connect()
        request = await self.asked(first)
        second = await self.connect()
        await self.answer(first, request, approved=False)
        await self.receive(first, "ASYNC_FINISH")
        chats = await Conversation.objects.acount()
        for socket in (second, first):
            frame = await self.answer(socket, request, approved=True)
            self.assertEqual(frame["type"], "ASYNC_APPROVAL_RESULT", frame)
            self.assertEqual(frame["data"]["decision"], "rejected")
            self.assertTrue(frame["data"]["already_decided"])
            self.assertIn("already rejected", frame["content"])
            # The next question belongs to the chat that it was about.
            await socket.send_json_to({"query": "Thanks"})
            await self.receive(socket, "ASYNC_FINISH")
            await socket.disconnect(timeout=5)
            self.assertEqual(await Conversation.objects.acount(), chats)
        self.assertEqual(await self.description(), self.before)

    async def test_requests_that_nobody_can_answer_any_more(self) -> None:
        first = await self.connect()
        request = await self.asked(first)
        await first.disconnect(timeout=5)

        async def elsewhere():
            """A chat about another corpus does not take it over."""
            corpus = await self.other_corpus()
            return await self.connect(corpus=corpus), request

        async def another_chat():
            chat = await Conversation.objects.acreate(
                creator=self.user,
                chat_with_corpus=self.corpus,
                conversation_type=ConversationTypeChoices.CHAT,
            )
            return await self.connect(chat), request

        async def no_request():
            """The message of a question, and one that does not exist."""
            human = await ChatMessage.objects.filter(msg_type="HUMAN").alatest("pk")
            return await self.connect(), human.pk

        async def missing():
            return await self.connect(), request + 1000

        async def cancelled():
            await self.change(request, state=MessageState.CANCELLED)
            return await self.connect(), request

        for case in (elsewhere, another_chat, no_request, missing, cancelled):
            with self.subTest(case.__name__):
                socket, message_id = await case()
                before = await Conversation.objects.acount()
                await self.assert_closed(socket, message_id)
                self.assertEqual(await Conversation.objects.acount(), before)
                await socket.disconnect(timeout=5)

    async def test_the_request_to_somebody_else(self) -> None:
        """Nobody answers for the person who was asked, in a shared chat either."""
        for is_public in (False, True):
            request = await self.request_in_a_foreign_chat(is_public)
            foreign = await Conversation.objects.alatest("pk")
            for chat in (None, foreign) if is_public else (None,):
                with self.subTest(is_public=is_public, named=bool(chat)):
                    socket = await self.connect(chat)
                    await self.assert_closed(socket, request)
                    # A chat that was not named is not joined either.
                    await socket.send_json_to({"query": "Hello"})
                    await self.receive(socket, "ASYNC_FINISH")
                    answer = await ChatMessage.objects.alatest("pk")
                    joined = answer.conversation_id == foreign.pk
                    self.assertEqual(joined, chat is not None)
                    await self.assert_closed(socket, request)
                    await socket.disconnect(timeout=5)
                    waiting = ChatMessage.objects.filter(
                        pk=request, data__state=MessageState.AWAITING_APPROVAL
                    )
                    self.assertTrue(await waiting.aexists())

    async def test_a_document_with_its_corpus_and_without(self) -> None:
        """The same call does something else there. A chat about a document can be open
        in both ways, and each answers for itself."""

        async def model(messages, info):
            if getattr(messages[-1].parts[-1], "content", None) == QUESTION:
                note = {"title": "Rent", "content": "Rent is 10"}
                yield {0: DeltaToolCall("add_document_note", json.dumps(note))}
            else:
                yield "It is done"

        self.enterContext(
            patch(MODEL, return_value=FunctionModel(stream_function=model))
        )
        document = await self.document_in(self.corpus)
        first = await self.connect(document_id=document.pk)
        request = await self.asked(first, tool="add_document_note")
        await first.disconnect(timeout=5)
        chat = await Conversation.objects.aget(chat_with_document=document)

        for named in (None, chat):
            with self.subTest(named=bool(named)):
                socket = await self.connect(
                    named, without_corpus=True, document_id=document.pk
                )
                await self.assert_closed(socket, request)
                # Nor does an agent that is there already act on it.
                await socket.send_json_to({"query": "Hello"})
                await self.receive(socket, "ASYNC_FINISH")
                await self.assert_closed(socket, request)
                await socket.disconnect(timeout=5)
        self.assertFalse(await Note.objects.aexists())

        socket = await self.connect(document_id=document.pk)
        frame = await self.answer(socket, request)
        self.assertEqual(frame["type"], "ASYNC_APPROVAL_RESULT", frame)
        await self.receive(socket, "ASYNC_FINISH")
        await socket.disconnect(timeout=5)
        self.assertEqual((await Note.objects.aget()).corpus_id, self.corpus.pk)

    def test_requests_from_before_their_corpus_was_stored(self) -> None:
        document = async_to_sync(self.document_in)(self.corpus)
        for about, found in (
            ({"chat_with_corpus": self.corpus}, True),
            ({"chat_with_document": document}, False),
        ):
            with self.subTest(list(about)):
                chat = Conversation.objects.create(
                    creator=self.user,
                    conversation_type=ConversationTypeChoices.CHAT,
                    **about,
                )
                request = ChatMessage.objects.create(
                    conversation=chat,
                    creator=self.user,
                    msg_type="LLM",
                    data={"pending_tool_call": {"name": TOOL}},
                )
                answer = ConversationService.find_request(
                    self.user,
                    request.pk,
                    document=about.get("chat_with_document"),
                    corpus=self.corpus,
                )
                self.assertEqual(answer, request if found else None)

    @database_sync_to_async
    def document_in(self, corpus) -> Document:
        document = Document.objects.create(title="Lease", creator=self.user)
        return corpus.add_document(document=document, user=self.user)[0]

    @database_sync_to_async
    def other_corpus(self) -> Corpus:
        return Corpus.objects.create(title="Other", creator=self.user)

    @database_sync_to_async
    def change(self, request: int, **data) -> None:
        message = ChatMessage.objects.get(pk=request)
        message.data = {**(message.data or {}), **data}
        message.save()

    @database_sync_to_async
    def request_in_a_foreign_chat(self, is_public: bool) -> int:
        other, _ = User.objects.get_or_create(username="somebody-else")
        chat = Conversation.objects.create(
            creator=other,
            is_public=is_public,
            chat_with_corpus=self.corpus,
            conversation_type=ConversationTypeChoices.CHAT,
        )
        return ChatMessage.objects.create(
            conversation=chat,
            creator=other,
            msg_type="LLM",
            data={
                "state": MessageState.AWAITING_APPROVAL,
                "pending_tool_call": {"name": TOOL, "arguments": {"new_content": "x"}},
            },
        ).pk


class MarkedToolTests(AgentApprovalCase):
    """``AgentConfiguration.permission_required_tools`` in a chat."""

    @database_sync_to_async
    def agent(self, *marked, **fields) -> AgentConfiguration:
        fields = {"name": "Lister", "slug": "lister", "is_public": True, **fields}
        return AgentConfiguration.objects.create(
            creator=self.user, permission_required_tools=list(marked), **fields
        )

    async def assert_asks(self, socket, query=LIST):
        request = await self.asked(socket, query, READ_TOOL)
        frame = await self.answer(socket, request)
        self.assertEqual(frame["type"], "ASYNC_APPROVAL_RESULT", frame)
        finish = await self.receive(socket, "ASYNC_FINISH")
        self.assertEqual(finish["content"], "It is done")
        await socket.disconnect(timeout=5)

    async def test_the_agent_that_was_chosen(self) -> None:
        agent = await self.agent(READ_TOOL)
        await self.assert_asks(await self.connect(agent_id=agent.pk))

    async def test_a_default_agent(self) -> None:
        """Its instructions and tools do not count here, but its limits do."""
        agent = await self.agent(READ_TOOL)
        await Corpus.objects.filter(pk=self.corpus.pk).aupdate(default_agent=agent)
        await self.assert_asks(await self.connect())

    async def test_an_agent_without_marks(self) -> None:
        agent = await self.agent()
        socket = await self.connect(agent_id=agent.pk)
        await socket.send_json_to({"query": LIST})
        finish = await self.receive(socket, "ASYNC_FINISH")
        self.assertEqual(finish["content"], "It is done")
        await socket.disconnect(timeout=5)

    async def test_an_agent_that_is_mentioned(self) -> None:
        """It is not stored, so it goes on from what is in memory."""
        await self.agent(READ_TOOL)
        for approved, said in ((True, "It is done"), (False, "rejected by user")):
            with self.subTest(approved=approved):
                socket = await self.connect()
                query = f"[Lister](/agents/lister) {LIST}"
                request = await self.asked(socket, query, READ_TOOL)
                frame = await self.answer(socket, request, approved=approved)
                self.assertEqual(frame["type"], "ASYNC_APPROVAL_RESULT", frame)
                finish = await self.receive(socket, "ASYNC_FINISH")
                self.assertTrue(finish["data"].get("pinned_message_id"), finish)
                self.assertIn(said, finish["content"])
                finish = await self.receive(socket, "ASYNC_FINISH")
                self.assertEqual(finish["content"], "It is done")
                await socket.disconnect(timeout=5)

    async def test_a_second_answer_is_not_for_the_next_prompt(self) -> None:
        """Both are shown with the message of the agent that passes them on."""
        await self.agent(READ_TOOL)

        async def model(messages, info):
            parts = [part for message in messages for part in message.parts]
            if HELPER in {tool.name for tool in info.function_tools}:
                async for delta in scripted_model(messages, info):
                    yield delta
            elif sum(isinstance(part, ToolReturnPart) for part in parts) < 2:
                yield {0: DeltaToolCall(READ_TOOL, "{}")}
            else:
                yield "It is done"

        self.enterContext(
            patch(MODEL, return_value=FunctionModel(stream_function=model))
        )
        socket = await self.connect()
        request = await self.asked(
            socket, f"[Lister](/agents/lister) {LIST}", READ_TOOL
        )
        first = self.prompt
        answer = {"approval_decision": True, "llm_message_id": request}
        await self.answer(socket, request)
        following = (await self.receive(socket, "ASYNC_APPROVAL_NEEDED"))["data"]
        self.assertEqual(following["message_id"], request)
        self.assertNotEqual(following["approval_id"], first)

        await socket.send_json_to({**answer, "approval_id": first})
        self.prompt = following["approval_id"]
        frame = await self.answer(socket, request + 1)
        self.assertEqual(frame["data"]["error_type"], WS_ERROR_REQUEST_CLOSED)
        frame = await self.answer(socket, request, approved=False)
        self.assertEqual(frame["data"]["decision"], "rejected", frame)
        await self.receive(socket, "ASYNC_FINISH")
        await socket.disconnect(timeout=5)

        socket = await self.connect()
        self.prompt = first
        frame = await self.answer(socket, request)
        self.assertEqual(frame["data"]["error_type"], WS_ERROR_REQUEST_CLOSED)
        await socket.disconnect(timeout=5)

    async def test_a_client_that_does_not_name_the_prompt(self) -> None:
        """It hears that this did not count, and the turn goes on without the call."""
        await self.agent(READ_TOOL)
        socket = await self.connect()
        request = await self.asked(
            socket, f"[Lister](/agents/lister) {LIST}", READ_TOOL
        )
        self.prompt = None
        frame = await self.answer(socket, request)
        self.assertEqual(frame["data"]["error_type"], WS_ERROR_REQUEST_CLOSED)
        result = await self.receive(socket, "ASYNC_APPROVAL_RESULT")
        self.assertEqual(result["data"]["decision"], "rejected")
        finish = await self.receive(socket, "ASYNC_FINISH")
        self.assertIn("rejected by user", finish["content"])
        await self.receive(socket, "ASYNC_FINISH")
        await socket.disconnect(timeout=5)

    async def test_a_visitor_without_an_account(self) -> None:
        await Corpus.objects.filter(pk=self.corpus.pk).aupdate(is_public=True)
        agent = await self.agent(READ_TOOL)
        self.subprotocols = []
        await self.assert_asks(await self.connect(agent_id=agent.pk))

        first = await self.connect(agent_id=agent.pk)
        request = await self.asked(first, LIST, READ_TOOL)
        for already_decided in (None, True):
            frame = await self.answer(first, request)
            self.assertEqual(frame["type"], "ASYNC_APPROVAL_RESULT", frame)
            self.assertEqual(frame["data"].get("already_decided"), already_decided)
            if not already_decided:
                await self.receive(first, "ASYNC_FINISH")
        request = await self.asked(first, LIST, READ_TOOL)
        await first.disconnect(timeout=5)
        second = await self.connect(agent_id=agent.pk)
        frame = await self.answer(second, request)
        self.assertEqual(frame["data"]["error_type"], WS_ERROR_REQUEST_CLOSED)
        await second.disconnect(timeout=5)

    async def test_a_reply_in_a_thread(self) -> None:
        """Nobody answers there, so the agent does without the tools that ask."""
        agent = await self.agent(READ_TOOL)
        offered = []

        async def model(messages, info):
            offered.append({tool.name for tool in info.function_tools})
            yield "It is done"

        with patch(MODEL, return_value=FunctionModel(stream_function=model)):
            reply = await self.reply_in_a_thread(agent)
        self.assertEqual(reply["status"], "success")
        self.assertIn("get_corpus_description", offered[0])
        self.assertNotIn(READ_TOOL, offered[0])
        self.assertFalse(offered[0] & TOOLS_REQUIRING_APPROVAL)

    @sync_to_async(thread_sensitive=False)
    def reply_in_a_thread(self, agent) -> dict:
        thread = Conversation.objects.create(
            creator=self.user,
            chat_with_corpus=self.corpus,
            conversation_type=ConversationTypeChoices.THREAD,
        )
        message = ChatMessage.objects.create(
            conversation=thread, creator=self.user, msg_type="HUMAN", content=LIST
        )
        try:
            return generate_agent_response(message.pk, agent.pk, self.user.pk)
        finally:
            connection.close()

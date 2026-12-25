"""How much work open sockets cause, and when they are told about a change."""

import asyncio
from unittest.mock import patch

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.test import SimpleTestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from walls import barriers

from config.websocket.consumers.notification_updates import (
    get_notification_channel_group,
)
from config.websocket.consumers.unified_agent_conversation import (
    UnifiedAgentConsumer,
)
from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.annotations.models import Annotation
from opencontractserver.badges.models import Badge, UserBadge
from opencontractserver.conversations.models import ChatMessage, Conversation
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.llms.agents.core_agents import (
    ContentEvent,
    FinalEvent,
    ThoughtEvent,
)
from opencontractserver.notifications.models import Notification
from opencontractserver.shared.services.base import BaseService
from opencontractserver.tasks.agent_tasks import (
    generate_agent_response,
    get_thread_channel_group,
)
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user
from opencontractserver.utils.text_stream import PacedText

User = get_user_model()


class Listener:
    """Another process that has joined a channel group."""

    def __init__(self, group):
        self.layer = get_channel_layer()
        self.channel = async_to_sync(self.layer.new_channel)()
        async_to_sync(self.layer.group_add)(group, self.channel)

    def received(self):
        async def drain():
            messages = []
            while True:
                try:
                    async with asyncio.timeout(0.05):
                        messages.append(await self.layer.receive(self.channel))
                except TimeoutError:
                    return messages

        return async_to_sync(drain)()


class PacedTextTests(SimpleTestCase):
    def run_with(self, scenario, publish=None):
        sent = []

        async def record(text):
            sent.append(text)

        async def run():
            await scenario(PacedText(publish or record, 0.02))

        asyncio.run(run())
        return sent

    def test_pieces_of_one_interval_become_one_message(self):
        async def scenario(text):
            for piece in "one message":
                text.add(piece)
            await text.flush()

        self.assertEqual(self.run_with(scenario), ["one message"])

    def test_text_does_not_wait_for_the_next_piece(self):
        async def scenario(text):
            text.add("before the pause")
            await asyncio.sleep(0.1)
            text.add("after it")
            await asyncio.sleep(0.1)

        self.assertEqual(self.run_with(scenario), ["before the pause", "after it"])

    def test_messages_keep_their_order_when_publishing_is_slow(self):
        sent: list[str] = []

        async def slow_at_first(text):
            await asyncio.sleep(0 if sent or text != "first" else 0.05)
            sent.append(text)

        async def scenario(text):
            text.add("first")
            await asyncio.sleep(0.03)  # the timer is publishing "first" now
            text.add("second")
            await text.flush()

        self.run_with(scenario, slow_at_first)
        self.assertEqual(sent, ["first", "second"])

    def test_a_failed_publication_does_not_stop_the_writer(self):
        async def fail(text):
            raise ConnectionError("no Redis")

        async def scenario(text):
            text.add("lost")
            await text.flush()

        with self.assertLogs("opencontractserver.utils.text_stream", "WARNING"):
            self.run_with(scenario, fail)


class ThreadReplyTests(TransactionTestCase):
    """A real run of the task; only the language model is replaced."""

    def setUp(self):
        self.user = User.objects.create_user(username="asker")
        corpus = Corpus.objects.create(title="Leases", creator=self.user)
        self.thread = Conversation.objects.create(
            conversation_type="thread", chat_with_corpus=corpus, creator=self.user
        )
        self.question = ChatMessage.objects.create(
            conversation=self.thread,
            msg_type="HUMAN",
            content="When does it end?",
            creator=self.user,
        )
        self.agent = AgentConfiguration.objects.create(
            name="Clerk",
            system_instructions="Answer.",
            scope="CORPUS",
            corpus=corpus,
            creator=self.user,
        )

    def test_a_long_reply_takes_few_messages(self):
        before = [f"word{i} " for i in range(300)]
        after = ["It ", "ends ", "in ", "May."]

        class Model:
            async def stream(self, *args, **kwargs):
                for word in before:
                    yield ContentEvent(content=word)
                    await asyncio.sleep(0)
                yield ThoughtEvent(
                    thought="Searching", metadata={"tool_name": "search"}
                )
                for word in after:
                    yield ContentEvent(content=word)
                yield FinalEvent(content="")

        async def for_corpus(**kwargs):
            return Model()

        viewer = Listener(get_thread_channel_group(self.thread.pk))
        with patch("opencontractserver.llms.api.agents.for_corpus", for_corpus):
            result = generate_agent_response(
                self.question.pk, self.agent.pk, self.user.pk
            )
        self.assertEqual(result["status"], "success")

        messages = viewer.received()
        kinds = [message["type"] for message in messages]
        tool_call = kinds.index("agent_tool_call")

        def streamed(part):
            return "".join(m["token"] for m in part if "token" in m)

        self.assertEqual(streamed(messages[:tool_call]), "".join(before))
        self.assertEqual(streamed(messages[tool_call:]), "".join(after))
        self.assertLess(kinds.count("agent_stream_token"), 30)
        self.assertEqual(kinds[-1], "agent_stream_complete")
        self.assertEqual(messages[-1]["content"], "".join(before + after))
        self.assertEqual(
            ChatMessage.objects.get(pk=result["message_id"]).content,
            "".join(before + after),
        )


class NotificationBroadcastTests(TransactionTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="recipient")
        self.badge = Badge.objects.create(
            name="Reviewer", description="Reviews", icon="Eye", creator=self.user
        )
        self.browser = Listener(get_notification_channel_group(self.user.pk))

    def test_the_broadcast_waits_for_the_commit(self):
        with transaction.atomic():
            UserBadge.objects.create(user=self.user, badge=self.badge)
            notification = Notification.objects.get(recipient=self.user)
            self.assertEqual(self.browser.received(), [])

        (message,) = self.browser.received()
        self.assertEqual(message["type"], "notification_created")
        self.assertEqual(message["notification_id"], str(notification.pk))

    def test_a_rolled_back_notification_is_never_sent(self):
        with self.assertRaises(ZeroDivisionError), transaction.atomic():
            UserBadge.objects.create(user=self.user, badge=self.badge)
            raise ZeroDivisionError
        self.assertEqual(self.browser.received(), [])

    def test_without_a_transaction_it_is_sent_at_once(self):
        UserBadge.objects.create(user=self.user, badge=self.badge)
        self.assertEqual(len(self.browser.received()), 1)


class AgentSocketRecheckTests(TransactionTestCase):
    """The chat socket asks for every frame whether the user still has access."""

    def setUp(self):
        self.owner = User.objects.create_user(username="owner")
        self.reader = User.objects.create_user(username="reader")
        self.stranger = User.objects.create_user(username="stranger")
        self.corpus = Corpus.objects.create(title="Deals", creator=self.owner)
        self.document, *_ = self.corpus.add_document(
            document=Document.objects.create(title="Lease", creator=self.owner),
            user=self.owner,
        )
        for subject in (self.corpus, self.document):
            set_permissions_for_obj_to_user(
                self.reader, subject, [PermissionTypes.READ]
            )
        self.chat = Conversation.objects.create(
            conversation_type="chat",
            chat_with_document=self.document,
            creator=self.reader,
        )

    def check(self, user):
        consumer = UnifiedAgentConsumer()
        consumer.corpus = self.corpus
        consumer.document = self.document
        consumer.conversation_id = self.chat.pk
        return async_to_sync(consumer._validate_resource_permissions)(user)

    def test_a_check_costs_one_small_query_per_resource(self):
        Annotation.objects.bulk_create(
            Annotation(
                document=self.document, corpus=self.corpus, creator=self.owner, page=1
            )
            for _ in range(20)
        )
        with CaptureQueriesContext(connection) as queries:
            self.assertTrue(self.check(self.reader))
        self.assertEqual(len(queries), 3)
        for query in queries:
            self.assertNotIn("RECURSIVE", query["sql"])
            self.assertRegex(query["sql"], r"^SELECT (DISTINCT )?1 AS")

    def test_walls_add_one_small_query(self):
        with self.settings(WALLS_ENFORCE_WALLS=True):
            with CaptureQueriesContext(connection) as queries:
                self.assertTrue(self.check(self.reader))
            self.assertEqual(len(queries), 4)
            barriers.screen("S", parties=[self.reader], objects=[self.corpus])
            self.assertFalse(self.check(self.reader))

    def test_connecting_does_not_load_the_annotations_of_the_document(self):
        consumer = UnifiedAgentConsumer()
        consumer.corpus_id = self.corpus.pk
        consumer.document_id = self.document.pk
        load = async_to_sync(consumer._load_resources)
        with CaptureQueriesContext(connection) as queries:
            self.assertTrue(load(self.reader))
        self.assertEqual(consumer.document, self.document)
        for query in queries:
            self.assertNotIn('FROM "annotations_', query["sql"])
        self.assertFalse(load(self.stranger))

    def test_losing_any_one_resource_ends_access(self):
        self.assertFalse(self.check(self.stranger))
        for subject in (self.corpus, self.document):
            with self.subTest(subject=subject):
                self.assertTrue(self.check(self.reader))
                set_permissions_for_obj_to_user(self.reader, subject, [])
                self.assertFalse(self.check(self.reader))
                set_permissions_for_obj_to_user(
                    self.reader, subject, [PermissionTypes.READ]
                )
        Conversation.objects.filter(pk=self.chat.pk).update(creator=self.owner)
        self.assertFalse(self.check(self.reader))

    def test_it_agrees_with_loading_the_row(self):
        for model, row in (
            (Corpus, self.corpus),
            (Document, self.document),
            (Conversation, self.chat),
        ):
            for user in (self.owner, self.reader, self.stranger, None):
                for pk in (row.pk, row.pk + 1000, None, "x", 10**30):
                    with self.subTest(model=model, user=user, pk=pk):
                        self.assertEqual(
                            BaseService.is_readable(model, pk, user),
                            BaseService.get_or_none(model, pk, user) is not None,
                        )

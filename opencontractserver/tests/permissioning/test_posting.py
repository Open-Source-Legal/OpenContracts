"""One rule for writing in a conversation, and one way to do it."""

from concurrent.futures import ThreadPoolExecutor
from unittest import skipUnless
from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.core.exceptions import (
    ObjectDoesNotExist,
    PermissionDenied,
    ValidationError,
)
from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from walls import barriers

from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.constants.conversations import MAX_MESSAGE_LENGTH
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
    MessageTypeChoices,
)
from opencontractserver.conversations.services import ConversationService
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.llms.agents.core_agents import (
    _aget_conversation_visible_to_user,
)
from opencontractserver.llms.tools.moderation_tools import add_thread_message
from opencontractserver.mcp.tools import create_thread_message
from opencontractserver.research.models import ResearchReport
from opencontractserver.tasks.agent_tasks import generate_agent_response
from opencontractserver.tasks.research_tasks import _insert_completion_chat_message
from opencontractserver.tests.helpers import execute_as, wait_for_a_blocked_query
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)

CREATE = """
    mutation ($corpus: String!, $text: String!) {
        createThread(corpusId: $corpus, title: "Rent", initialMessage: $text) {
            ok message obj { id }
        }
    }
"""
POST = """
    mutation ($id: String!, $text: String!) {
        createThreadMessage(conversationId: $id, content: $text) { ok message }
    }
"""
REPLY = """
    mutation ($id: String!, $text: String!) {
        replyToMessage(parentMessageId: $id, content: $text) { ok message }
    }
"""
EDIT = """
    mutation ($id: ID!, $text: String!) {
        updateMessage(messageId: $id, content: $text) { ok message }
    }
"""
TRIGGER = (
    "opencontractserver.tasks.agent_tasks.trigger_agent_responses_for_message.delay"
)


class PostingCase(TransactionTestCase):
    """``owner`` has the matter and started the thread. ``member`` may read both."""

    def setUp(self):
        self.owner, self.member, self.outsider = (
            User.objects.create_user(username=name)
            for name in ("post-owner", "post-member", "post-outsider")
        )
        self.corpus = Corpus.objects.create(title="Matter", creator=self.owner)
        grant(self.member, self.corpus, [P.READ])
        self.thread = Conversation.objects.create(
            title="Rent",
            chat_with_corpus=self.corpus,
            conversation_type=ConversationTypeChoices.THREAD,
            creator=self.owner,
        )
        self.first = ChatMessage.objects.create(
            conversation=self.thread,
            msg_type=MessageTypeChoices.HUMAN,
            content="Rent is 10",
            creator=self.owner,
        )
        self.agent = AgentConfiguration.objects.create(
            name="Helper",
            slug="helper",
            system_instructions="Help",
            is_public=True,
            creator=self.owner,
        )
        self.mention = "[@helper](/agents/helper) recap"

    # -- every way to write in the thread ------------------------------------------
    def by_graphql(self, user, text):
        thread = to_global_id("ConversationType", self.thread.pk)
        return execute_as(user, POST, id=thread, text=text)["createThreadMessage"]["ok"]

    def by_reply(self, user, text):
        first = to_global_id("MessageType", self.first.pk)
        return execute_as(user, REPLY, id=first, text=text)["replyToMessage"]["ok"]

    def by_mcp(self, user, text):
        try:
            create_thread_message(self.corpus.slug, self.thread.pk, text, user=user)
        except (ObjectDoesNotExist, PermissionDenied, ValidationError):
            return False
        return True

    def by_agent(self, user, text):
        try:
            add_thread_message(self.thread.pk, text, self.agent.pk, user.pk)
        except ValueError:
            return False
        return True

    ways: tuple[str, ...] = ("by_graphql", "by_reply", "by_mcp", "by_agent")

    def assert_may_post(self, user, expected):
        for way in self.ways:
            with self.subTest(way, user=user.username):
                before = self.thread.chat_messages.count()
                self.assertEqual(getattr(self, way)(user, "Rent is 12"), expected)
                self.assertEqual(self.thread.chat_messages.count(), before + expected)


class PostingRuleTests(TestCase, PostingCase):
    def test_whoever_can_read_the_thread_writes_in_it(self):
        self.assert_may_post(self.owner, True)
        self.assert_may_post(self.member, True)
        self.assert_may_post(self.outsider, False)

    def test_nobody_writes_in_a_locked_or_deleted_thread(self):
        for change in ({"is_locked": True}, {"deleted_at": timezone.now()}):
            with self.subTest(change=change):
                rows = Conversation.all_objects.filter(pk=self.thread.pk)
                rows.update(is_locked=False, deleted_at=None)
                rows.update(**change)
                for user in (self.owner, self.member):
                    self.assert_may_post(user, False)

    def test_an_author_who_lost_the_matter_stops_writing(self):
        ChatMessage.objects.filter(pk=self.first.pk).update(creator=self.member)
        grant(self.member, self.corpus, [])
        self.assertTrue(self.first.user_can(self.member, P.READ))
        self.assert_may_post(self.member, False)

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_nobody_writes_behind_a_wall(self):
        barriers.screen("Conflict", [self.owner, self.member], [self.corpus])
        for user in (self.owner, self.member):
            self.assert_may_post(user, False)

    def assert_no_answer_for(self, user):
        outcome = generate_agent_response(self.first.pk, self.agent.pk, user.pk)
        self.assertEqual(outcome["error"], "Conversation not available")
        self.assertEqual(self.thread.chat_messages.count(), 1)

    def test_an_agent_does_not_answer_in_a_thread_locked_meanwhile(self):
        self.thread.lock(self.owner)
        self.assert_no_answer_for(self.member)

    def test_nothing_is_written_for_a_deactivated_account(self):
        for user in (self.owner, self.member):
            User.objects.filter(pk=user.pk).update(is_active=False)
            user.refresh_from_db()
            self.assert_no_answer_for(user)
            self.assert_may_post(user, False)

    def test_a_report_is_announced_where_its_creator_may_post(self):
        """The announcement names a report that other readers cannot open."""
        report = ResearchReport.objects.create(
            title="Rent",
            corpus=self.corpus,
            conversation=self.thread,
            prompt="x",
            creator=self.member,
        )
        for change, announced in (
            (lambda: None, 1),
            (lambda: grant(self.member, self.corpus, []), 1),
            (lambda: grant(self.member, self.corpus, [P.READ]), 2),
            (lambda: self.thread.lock(self.owner), 2),
        ):
            change()
            _insert_completion_chat_message(report)
            messages = self.thread.chat_messages.filter(
                msg_type=MessageTypeChoices.SYSTEM
            )
            self.assertEqual(messages.count(), announced)

    def test_a_locked_thread_says_so_only_to_its_readers(self):
        self.thread.lock(self.owner)
        thread = to_global_id("ConversationType", self.thread.pk)
        for user, message in (
            (self.member, "This thread is locked"),
            (self.outsider, "Cannot post in this thread"),
        ):
            outcome = execute_as(user, POST, id=thread, text="x")["createThreadMessage"]
            self.assertEqual(outcome, {"ok": False, "message": message})

    def test_a_reply_stays_in_the_conversation_it_is_sent_to(self):
        other = Conversation.objects.create(
            title="Other",
            chat_with_corpus=self.corpus,
            conversation_type=ConversationTypeChoices.THREAD,
            creator=self.owner,
        )
        result = ConversationService.post_message(
            self.member, "x", conversation_id=other.pk, parent_id=self.first.pk
        )
        self.assertEqual(result.error, ConversationService.MESSAGE_NOT_FOUND)


class MessageTests(TestCase, PostingCase):
    ways = ("by_graphql", "by_reply", "by_mcp")

    def test_every_way_has_the_same_limits(self):
        for text, expected in (
            ("", False),
            (" \n ", False),
            ("x" * MAX_MESSAGE_LENGTH, True),
            ("x" * (MAX_MESSAGE_LENGTH + 1), False),
        ):
            for way in self.ways:
                with self.subTest(way, length=len(text)):
                    self.assertEqual(getattr(self, way)(self.member, text), expected)
            with self.subTest("by_agent", length=len(text)):
                self.assertEqual(self.by_agent(self.member, text), expected)
            with self.subTest("edit", length=len(text)):
                message = to_global_id("MessageType", self.first.pk)
                outcome = execute_as(self.owner, EDIT, id=message, text=text)
                self.assertEqual(outcome["updateMessage"]["ok"], expected)

    def test_a_thread_is_not_started_without_its_first_message(self):
        corpus = to_global_id("CorpusType", self.corpus.pk)
        for text, ok in (("x" * (MAX_MESSAGE_LENGTH + 1), False), ("Hello", True)):
            with self.subTest(length=len(text)):
                before = Conversation.objects.count()
                outcome = execute_as(self.member, CREATE, corpus=corpus, text=text)
                self.assertEqual(outcome["createThread"]["ok"], ok)
                self.assertEqual(Conversation.objects.count(), before + ok)

    def test_the_author_can_edit_what_they_wrote(self):
        for way in self.ways:
            with self.subTest(way):
                self.assertTrue(getattr(self, way)(self.member, "  Rent is 12 "))
                message = ChatMessage.objects.latest("pk")
                self.assertEqual(
                    (message.content, message.creator, message.msg_type),
                    ("Rent is 12", self.member, MessageTypeChoices.HUMAN),
                )
                self.assertTrue(message.user_can(self.member, P.CRUD))

    def test_the_answer_of_an_agent_cannot_be_rewritten(self):
        """It belongs to whoever asked, and would still look like the agent's."""
        self.assertTrue(self.by_agent(self.member, "Rent is 12"))
        answer = ChatMessage.objects.latest("pk")
        message = to_global_id("MessageType", answer.pk)
        for user in (self.member, self.owner):
            grant(user, answer, [P.CRUD])
            outcome = execute_as(user, EDIT, id=message, text="Rent is 13")
            self.assertFalse(outcome["updateMessage"]["ok"])
        answer.refresh_from_db()
        self.assertEqual(answer.content, "Rent is 12")

    def test_the_author_of_a_deleted_message_is_told_so(self):
        """Also in a thread of someone else. To others it does not exist."""
        mine = ChatMessage.objects.create(
            conversation=self.thread,
            msg_type="HUMAN",
            content="Rent is 11",
            creator=self.member,
            deleted_at=timezone.now(),
        )
        message = to_global_id("MessageType", mine.pk)
        answers = {
            user: execute_as(user, EDIT, id=message, text="Rent is 13")["updateMessage"]
            for user in (self.member, self.outsider)
        }
        self.assertFalse(any(answer["ok"] for answer in answers.values()))
        self.assertIn("deleted", answers[self.member]["message"])
        self.assertNotIn("deleted", answers[self.outsider]["message"])

    def test_nobody_edits_in_a_locked_or_deleted_thread(self):
        admin = User.objects.create_superuser(username="post-admin")
        message = to_global_id("MessageType", self.first.pk)
        for change in ({"is_locked": True}, {"deleted_at": timezone.now()}):
            rows = Conversation.all_objects.filter(pk=self.thread.pk)
            rows.update(**{"is_locked": False, "deleted_at": None, **change})
            for user in (self.owner, admin):
                with self.subTest(change=change, user=user.username):
                    outcome = execute_as(user, EDIT, id=message, text="Rent is 13")
                    self.assertFalse(outcome["updateMessage"]["ok"])

    def test_a_mentioned_agent_is_asked_once_the_message_is_saved(self):
        for way in self.ways:
            with self.subTest(way), patch(TRIGGER) as trigger:
                with self.captureOnCommitCallbacks(execute=True):
                    self.assertTrue(getattr(self, way)(self.member, self.mention))
                    trigger.assert_not_called()
                message = ChatMessage.objects.latest("pk")
                trigger.assert_called_once_with(
                    message_id=message.pk, user_id=self.member.pk
                )
                self.assertEqual(list(message.mentioned_agents.all()), [self.agent])

    def test_a_mention_that_cannot_be_linked_does_not_cost_the_message(self):
        document = Document.objects.create(title="Lease", creator=self.owner)

        def broken(message, mentions):
            message.mentioned_agents.add(self.agent)
            message.source_document = document
            message.save()
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1 / 0")

        with patch(
            "opencontractserver.conversations.services.conversation_service"
            ".link_message_to_resources",
            broken,
        ):
            for way in self.ways:
                with self.subTest(way):
                    self.assertTrue(getattr(self, way)(self.member, self.mention))
                    message = ChatMessage.objects.latest("pk")
                    self.assertEqual(message.content, self.mention)
                    self.assertFalse(message.mentioned_agents.exists())
            result = ConversationService.post_message(
                self.member, self.mention, conversation_id=self.thread.pk
            )
            assert result.value is not None
            self.assertIsNone(result.value.message.source_document)

    def test_a_broker_that_is_down_does_not_cost_the_message(self):
        with patch(TRIGGER, side_effect=ConnectionError):
            with self.captureOnCommitCallbacks(execute=True):
                self.assertTrue(self.by_graphql(self.member, self.mention))
        self.assertEqual(ChatMessage.objects.latest("pk").content, self.mention)


@skipUnless(connection.vendor == "postgresql", "SQLite has no row locks")
class RaceTests(PostingCase):
    def test_a_message_waits_for_a_moderator_who_was_first(self):
        texts = {
            "post": lambda: ConversationService.post_message(
                self.member, "Rent is 12", conversation_id=self.thread.pk
            ),
            "edit": lambda: ConversationService.edit_message(
                self.owner, self.first.pk, "Rent is 12"
            ),
        }

        def write(way):
            try:
                return texts[way]()
            finally:
                connection.close()

        for way in texts:
            with self.subTest(way), ThreadPoolExecutor(1) as pool:
                with transaction.atomic():
                    self.thread.lock(self.owner)
                    written = pool.submit(write, way)
                    wait_for_a_blocked_query()
                    self.assertFalse(written.done())
                self.assertEqual(
                    written.result(timeout=10).error, ConversationService.LOCKED
                )
            self.thread.unlock(self.owner)
        self.assertEqual(
            list(self.thread.chat_messages.values_list("content", flat=True)),
            ["Rent is 10"],
        )


class ResumeTests(PostingCase):
    """Continuing a conversation with an agent also writes in it."""

    ways = ("by_resuming",)

    def by_resuming(self, user, text):
        found = async_to_sync(_aget_conversation_visible_to_user)(
            self.thread.pk, user.pk, chat_with_corpus=self.corpus
        )
        if found is None:
            return False
        ChatMessage.objects.create(conversation=found, content=text, creator=user)
        return True

    def test_an_agent_resumes_where_its_user_may_post(self):
        self.assert_may_post(self.member, True)
        self.assert_may_post(self.outsider, False)
        self.thread.lock(self.owner)
        self.assert_may_post(self.member, False)

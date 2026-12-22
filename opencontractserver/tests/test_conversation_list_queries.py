"""The conversation list loads only the rows and counts that a query selects."""

from types import SimpleNamespace

from django.contrib.auth.models import Group
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from guardian.shortcuts import assign_perm

from config.graphql.core.relay import resolve_connection_from_iterable
from config.graphql.schema import schema
from config.graphql.testing import Client
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.users.models import User

MESSAGE_TABLE = f'FROM "{ChatMessage._meta.db_table}"'

# The badge count that every open document polls for.
BADGE_COUNT = "{ conversations(first: 1) { totalCount } }"

# The part of the thread list query that this module is about.
THREAD_LIST = """
  query ($first: Int) {
    conversations(first: $first) {
      totalCount
      pageInfo { hasNextPage }
      edges { node { title creator { username } chatMessages { totalCount } } }
    }
  }
"""


class ConversationListQueryTests(TestCase):
    user: User

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="reader", password="x")
        corpus = Corpus.objects.create(title="Leases", creator=cls.user)
        for number in range(8):
            thread = Conversation.objects.create(
                title=f"Thread {number}",
                creator=cls.user,
                chat_with_corpus=corpus,
                conversation_type=ConversationTypeChoices.THREAD,
            )
            for text in ("Is this binding?", "Yes.", "Thanks."):
                ChatMessage.objects.create(
                    conversation=thread,
                    creator=cls.user,
                    content=text,
                    msg_type="HUMAN",
                )

    def run_query(self, query, **variables):
        client = Client(schema, context_value=SimpleNamespace(user=self.user))
        with CaptureQueriesContext(
            connection,
        ) as captured:
            result = client.execute(query, variables=variables)
        self.assertNotIn("errors", result)
        return result["data"]["conversations"], [q["sql"] for q in captured]

    def test_messages_are_counted_but_never_loaded(self):
        data, statements = self.run_query(THREAD_LIST, first=5)

        self.assertEqual(data["totalCount"], 8)
        self.assertTrue(data["pageInfo"]["hasNextPage"])
        self.assertEqual(
            [edge["node"]["title"] for edge in data["edges"]],
            [f"Thread {number}" for number in (7, 6, 5, 4, 3)],
        )
        self.assertEqual(
            {edge["node"]["chatMessages"]["totalCount"] for edge in data["edges"]}, {3}
        )
        for sql in statements:
            if MESSAGE_TABLE in sql:
                self.assertIn("COUNT(", sql)

    def test_each_extra_row_costs_one_query(self):
        _, two_rows = self.run_query(THREAD_LIST, first=2)
        _, six_rows = self.run_query(THREAD_LIST, first=6)

        self.assertEqual(len(six_rows) - len(two_rows), 4)

    def test_badge_count_is_a_single_count(self):
        data, statements = self.run_query(BADGE_COUNT)

        self.assertEqual(data, {"totalCount": 8})
        self.assertEqual(len(statements), 1, statements)
        self.assertIn("COUNT(", statements[0])


class OverlappingAccessTests(TestCase):
    """Several reasons to see a row must still yield it once."""

    def test_conversation_and_message_are_listed_once(self):
        owner = User.objects.create_user(username="owner", password="x")
        reader = User.objects.create_user(username="reader", password="x")
        corpus = Corpus.objects.create(title="Open", creator=owner, is_public=True)
        thread = Conversation.objects.create(
            title="Shared",
            creator=owner,
            chat_with_corpus=corpus,
            conversation_type=ConversationTypeChoices.THREAD,
            is_public=True,
        )
        message = ChatMessage.objects.create(
            conversation=thread, creator=reader, content="Hi", msg_type="HUMAN"
        )
        assign_perm("read_conversation", reader, thread)
        assign_perm("read_chatmessage", reader, message)
        for name in ("partners", "associates"):
            group = Group.objects.create(name=name)
            reader.groups.add(group)
            assign_perm("read_conversation", group, thread)
            assign_perm("read_chatmessage", group, message)

        self.assertEqual(list(Conversation.objects.visible_to_user(reader)), [thread])
        self.assertEqual(list(ChatMessage.objects.visible_to_user(reader)), [message])


class LazyConnectionTests(TestCase):
    def test_rows_load_once_and_only_when_read(self):
        for name in ("a", "b", "c"):
            User.objects.create_user(username=name, password="x")
        users = User.objects.filter(username__in="abc").order_by("username")

        with self.assertNumQueries(1):
            page = resolve_connection_from_iterable(users, {"first": 2})
        with self.assertNumQueries(1):
            names = [edge.node.username for edge in page.edges]
            self.assertTrue(page.page_info.has_next_page)
            self.assertEqual(page.page_info.end_cursor, page.edges[-1].cursor)

        self.assertEqual(names, ["a", "b"])

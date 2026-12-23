"""A list resolves its per-row fields together, and row by row the answers match."""

import gc
import pickle
import weakref
from types import SimpleNamespace

from django.contrib.auth.models import AnonymousUser, Group
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from graphql import OperationType
from walls import barriers
from walls.shortcuts import assign_perm

from config.graphql.core.pages import answer_for_page, as_page, listed_with
from config.graphql.core.relay import resolve_visible_fk
from config.graphql.schema import schema
from config.graphql.testing import Client
from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.annotations.models import (
    TOKEN_LABEL,
    Annotation,
    AnnotationLabel,
    LabelSet,
)
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
    ConversationVote,
    MessageVote,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.notifications.models import (
    Notification,
    NotificationTypeChoices,
)
from opencontractserver.shared.prefetch_attrs import (
    load_permission_prefetches,
    permission_prefetch,
)
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

CORPUS_LIST = """
  query ($first: Int) {
    corpuses(first: $first, orderBy: "title") {
      edges { node { title myPermissions labelSet { title } } }
    }
  }
"""

THREAD = """
  query ($id: ID!) {
    conversation(id: $id) {
      allMessages {
        content
        creator { id }
        agentConfiguration { name }
        parentMessage { content }
        myPermissions
      }
    }
  }
"""

CONVERSATION_LIST = """
  query ($first: Int) {
    conversations(first: $first) {
      edges {
        node {
          title
          chatMessages { totalCount }
          userVote
          lockedBy { id }
          myPermissions
        }
      }
    }
  }
"""

MESSAGE_VOTES = """
  query ($id: ID!) {
    conversation(id: $id) { allMessages { content userVote } }
  }
"""

NOTIFICATIONS = """
  query ($first: Int) {
    notifications(first: $first) {
      edges { node { message { content } conversation { title } } }
    }
  }
"""

ANNOTATION_CARDS = """
  query ($first: Int) {
    annotations(first: $first) {
      edges { node { rawText corpus { title labelSet { title } } } }
    }
  }
"""


class QueryCounter(TestCase):
    def execute(self, query, user, **variables):
        """Return the data and the number of statements it takes on warm caches."""
        for _ in range(2):
            client = Client(schema, context_value=SimpleNamespace(user=user))
            with CaptureQueriesContext(connection) as captured:
                result = client.execute(query, variables=variables)
            self.assertNotIn("errors", result)
        return result["data"], len(captured)


class CorpusListTests(QueryCounter):
    """Rows of one page that the reader may see, use and open to different degrees."""

    owner: User
    reader: User
    direct: Corpus

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username="owner", password="x")
        cls.reader = User.objects.create_user(username="reader", password="x")
        group = Group.objects.create(name="associates")
        cls.reader.groups.add(group)

        def corpus(title, **kwargs):
            labels = LabelSet.objects.create(
                title=f"{title} labels",
                creator=cls.owner,
                is_public=kwargs.pop("open_labels", False),
            )
            return Corpus.objects.create(
                title=title, creator=cls.owner, label_set=labels, **kwargs
            )

        cls.direct = corpus("a direct", open_labels=True)
        assign_perm("read_corpus", cls.reader, cls.direct)
        assign_perm("update_corpus", cls.reader, cls.direct)
        assign_perm("read_corpus", group, corpus("b by group"))
        corpus("c public", is_public=True, open_labels=True)
        for number in range(5):
            corpus(f"d filler {number}", is_public=True)
        corpus("e hidden", open_labels=True)

    def test_each_row_keeps_its_own_permissions_and_label_set(self):
        data, _ = self.execute(CORPUS_LIST, self.reader, first=20)
        rows = {
            edge["node"]["title"]: (
                sorted(edge["node"]["myPermissions"]),
                edge["node"]["labelSet"],
            )
            for edge in data["corpuses"]["edges"]
        }

        self.assertNotIn("e hidden", rows)
        self.assertEqual(
            rows["a direct"],
            (["read_corpus", "update_corpus"], {"title": "a direct labels"}),
        )
        # Reading a corpus does not reveal a label set that is not shared.
        self.assertEqual(rows["b by group"], (["read_corpus"], None))
        self.assertEqual(
            rows["c public"], (["read_corpus"], {"title": "c public labels"})
        )

    def test_a_longer_page_takes_no_more_queries(self):
        for user in (self.reader, AnonymousUser()):
            with self.subTest(user=str(user)):
                _, short = self.execute(CORPUS_LIST, user, first=2)
                data, long = self.execute(CORPUS_LIST, user, first=6)
                self.assertEqual(len(data["corpuses"]["edges"]), 6)
                self.assertEqual(long, short)


class ThreadTests(QueryCounter):
    reader: User
    shared_agent: AgentConfiguration
    retired_agent: AgentConfiguration

    @classmethod
    def setUpTestData(cls):
        cls.reader = User.objects.create_user(username="reader", password="x")
        cls.shared_agent = cls.agent("Shared", is_active=True)
        cls.retired_agent = cls.agent("Retired", is_active=False)

    @classmethod
    def agent(cls, name, **kwargs):
        return AgentConfiguration.objects.create(
            name=name,
            description="Answers",
            system_instructions="Answer",
            scope="GLOBAL",
            creator=cls.reader,
            **kwargs,
        )

    def thread(self, messages):
        thread = Conversation.objects.create(
            title="Lease",
            creator=self.reader,
            conversation_type=ConversationTypeChoices.THREAD,
        )
        parent = None
        for number in range(messages):
            parent = ChatMessage.objects.create(
                conversation=thread,
                creator=User.objects.create_user(username=f"{thread.pk}-{number}"),
                content=str(number),
                msg_type="LLM",
                parent_message=parent,
                agent_configuration=(
                    self.retired_agent if number % 2 else self.shared_agent
                ),
            )
        return thread

    def read(self, thread):
        data, queries = self.execute(
            THREAD, self.reader, id=to_global_id("ConversationType", thread.pk)
        )
        return data["conversation"]["allMessages"], queries

    def test_messages_keep_their_author_agent_and_parent(self):
        thread = self.thread(4)
        ChatMessage.objects.filter(conversation=thread, content="1").update(
            deleted_at=timezone.now()
        )

        messages, _ = self.read(thread)

        self.assertEqual([m["content"] for m in messages], ["0", "2", "3"])
        self.assertEqual(
            [m["creator"]["id"] for m in messages],
            [
                to_global_id("UserType", pk)
                for pk in ChatMessage.objects.filter(conversation=thread)
                .order_by("created")
                .values_list("creator_id", flat=True)
            ],
        )
        # An inactive agent and a deleted parent stay hidden, as on a single row.
        self.assertEqual(
            [m["agentConfiguration"] for m in messages],
            [{"name": "Shared"}, {"name": "Shared"}, None],
        )
        self.assertEqual(
            [m["parentMessage"] for m in messages], [None, None, {"content": "2"}]
        )

    def test_a_longer_thread_takes_no_more_queries(self):
        _, short = self.read(self.thread(3))
        messages, long = self.read(self.thread(12))

        self.assertEqual(len(messages), 12)
        self.assertEqual(long, short)


class DiscussionFeedTests(QueryCounter):
    """The conversation list and the notification list of one reader."""

    owner: User
    reader: User
    corpus: Corpus

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username="owner", password="x")
        cls.reader = User.objects.create_user(username="reader", password="x")
        cls.corpus = Corpus.objects.create(
            title="Leases", creator=cls.owner, is_public=True
        )

    def thread(self, title, messages=0, corpus=None, **kwargs):
        thread = Conversation.objects.create(
            title=title,
            creator=self.owner,
            chat_with_corpus=corpus or self.corpus,
            conversation_type=ConversationTypeChoices.THREAD,
            **kwargs,
        )
        for number in range(messages):
            self.message(thread, f"{title} {number}")
        return thread

    def message(self, thread, content, **kwargs):
        return ChatMessage.objects.create(
            conversation=thread,
            creator=kwargs.pop("creator", self.owner),
            content=content,
            msg_type="HUMAN",
            **kwargs,
        )

    def nodes(self, query, field, first):
        data, queries = self.execute(query, self.reader, first=first)
        return [edge["node"] for edge in data[field]["edges"]], queries

    def test_conversations_keep_their_own_count_vote_and_lock(self):
        liked = self.thread("liked", messages=3, locked_by=self.owner)
        ChatMessage.objects.filter(content="liked 1").update(deleted_at=timezone.now())
        disliked = self.thread("disliked", messages=1)
        self.thread("empty")
        for thread, voter, vote in (
            (liked, self.reader, "upvote"),
            (disliked, self.reader, "downvote"),
            (disliked, self.owner, "upvote"),
        ):
            ConversationVote.objects.create(
                conversation=thread, creator=voter, vote_type=vote
            )

        nodes, _ = self.nodes(CONVERSATION_LIST, "conversations", 20)
        rows = {
            node["title"]: (node["chatMessages"]["totalCount"], node["userVote"])
            for node in nodes
        }

        self.assertEqual(
            rows,
            {"liked": (2, "UPVOTE"), "disliked": (1, "DOWNVOTE"), "empty": (0, None)},
        )
        self.assertEqual(
            {node["title"]: bool(node["lockedBy"]) for node in nodes},
            {"liked": True, "disliked": False, "empty": False},
        )

    def test_messages_keep_their_own_vote(self):
        thread = self.thread("voted", messages=3)
        for content, voter, vote in (
            ("voted 0", self.reader, "upvote"),
            ("voted 1", self.owner, "upvote"),
            ("voted 2", self.reader, "downvote"),
        ):
            MessageVote.objects.create(
                message=ChatMessage.objects.get(content=content),
                creator=voter,
                vote_type=vote,
            )

        data, _ = self.execute(
            MESSAGE_VOTES,
            self.reader,
            id=to_global_id("ConversationType", thread.pk),
        )

        self.assertEqual(
            [m["userVote"] for m in data["conversation"]["allMessages"]],
            ["UPVOTE", None, "DOWNVOTE"],
        )

    def test_notifications_hide_what_the_reader_can_no_longer_open(self):
        closed = Corpus.objects.create(title="Closed", creator=self.owner)
        open_thread = self.thread("open")
        closed_thread = self.thread("closed", corpus=closed)
        rows = [
            (open_thread, self.message(open_thread, "shown")),
            (
                open_thread,
                self.message(open_thread, "deleted", deleted_at=timezone.now()),
            ),
            (closed_thread, self.message(closed_thread, "secret")),
            (closed_thread, self.message(closed_thread, "mine", creator=self.reader)),
            (None, None),
        ]
        # The reader's first message earned a badge.
        Notification.objects.all().delete()
        for thread, message in rows:
            self.notify(thread, message)

        nodes, _ = self.nodes(NOTIFICATIONS, "notifications", 20)

        self.assertEqual(
            [
                (
                    node["message"] and node["message"]["content"],
                    node["conversation"] and node["conversation"]["title"],
                )
                for node in reversed(nodes)
            ],
            [("shown", "open"), (None, "open"), (None, None), ("mine", None)]
            + [(None, None)],
        )

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_walled_matter_disappears_from_both_lists(self):
        matter = Corpus.objects.create(
            title="Matter", creator=self.owner, is_public=True
        )
        for title, corpus in (("open", self.corpus), ("walled", matter)):
            thread = self.thread(title, messages=2, corpus=corpus)
            self.notify(thread, thread.chat_messages.first())
        barriers.screen("Conflict", parties=[self.reader], objects=[matter])

        threads, _ = self.nodes(CONVERSATION_LIST, "conversations", 20)
        notifications, _ = self.nodes(NOTIFICATIONS, "notifications", 20)

        self.assertEqual(
            [(node["title"], node["chatMessages"]["totalCount"]) for node in threads],
            [("open", 2)],
        )
        self.assertEqual(
            [node["conversation"] for node in reversed(notifications)],
            [{"title": "open"}, None],
        )
        self.assertEqual(
            [bool(node["message"]) for node in reversed(notifications)], [True, False]
        )

    def notify(self, thread, message):
        Notification.objects.create(
            recipient=self.reader,
            notification_type=NotificationTypeChoices.REPLY,
            conversation=thread,
            message=message,
        )

    def test_longer_lists_take_no_more_queries(self):
        for number in range(8):
            thread = self.thread(f"t{number}", messages=1, locked_by=self.owner)
            self.notify(thread, thread.chat_messages.get())

        for query, field in (
            (CONVERSATION_LIST, "conversations"),
            (NOTIFICATIONS, "notifications"),
        ):
            with self.subTest(field):
                _, short = self.nodes(query, field, 2)
                nodes, long = self.nodes(query, field, 8)
                self.assertEqual(len(nodes), 8)
                self.assertEqual(long, short)


class AnnotationCardTests(QueryCounter):
    def test_corpuses_and_label_sets_load_once_for_the_page(self):
        owner = User.objects.create_user(username="owner", password="x")
        label = AnnotationLabel.objects.create(
            text="Clause", label_type=TOKEN_LABEL, creator=owner
        )
        for number in range(6):
            corpus = Corpus.objects.create(
                title=f"Corpus {number}",
                creator=owner,
                label_set=LabelSet.objects.create(title=f"Set {number}", creator=owner),
            )
            document = Document.objects.create(title="Lease", creator=owner)
            document, *_ = corpus.add_document(document=document, user=owner)
            Annotation.objects.create(
                document=document,
                corpus=corpus,
                annotation_label=label,
                raw_text=str(number),
                creator=owner,
                json={},
            )

        _, short = self.execute(ANNOTATION_CARDS, owner, first=2)
        data, long = self.execute(ANNOTATION_CARDS, owner, first=6)

        nodes = [edge["node"] for edge in data["annotations"]["edges"]]
        self.assertEqual(len(nodes), 6)
        for node in nodes:
            number = node["rawText"]
            self.assertEqual(
                node["corpus"],
                {"title": f"Corpus {number}", "labelSet": {"title": f"Set {number}"}},
            )
        self.assertEqual(long, short)


class PermissionPrefetchTests(TestCase):
    def test_a_revoked_grant_is_read_again(self):
        owner = User.objects.create_user(username="owner", password="x")
        reader = User.objects.create_user(username="reader", password="x")
        rows = [Corpus.objects.create(title=t, creator=owner) for t in "ab"]
        for row in rows:
            set_permissions_for_obj_to_user(reader, row, [PermissionTypes.READ])

        load_permission_prefetches(rows, reader)
        with self.assertNumQueries(0):
            load_permission_prefetches(rows, reader)
        set_permissions_for_obj_to_user(reader, rows[0], [])
        load_permission_prefetches(rows, reader)

        self.assertEqual(
            [len(permission_prefetch(row, reader.pk)) for row in rows], [0, 1]
        )


class ForeignKeyTests(TestCase):
    """``resolve_visible_fk`` for rows of one page and for a row on its own."""

    owner: User
    corpus: Corpus

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username="owner", password="x")
        cls.corpus = Corpus.objects.create(title="Private", creator=cls.owner)

    def corpus_of(self, row, context, operation=OperationType.QUERY):
        info = SimpleNamespace(
            context=context, operation=SimpleNamespace(operation=operation)
        )
        return resolve_visible_fk(row, info, "corpus_id", "CorpusType")

    def test_viewers_do_not_share_what_a_request_remembers(self):
        stranger = User.objects.create_user(username="stranger", password="x")
        context = SimpleNamespace(user=self.owner)
        row = Annotation(corpus_id=self.corpus.pk)

        for viewer, expected in ((self.owner, self.corpus), (stranger, None)) * 2:
            context.user = viewer
            self.assertEqual(self.corpus_of(row, context), expected)

    def test_a_later_payload_of_a_mutation_shows_the_new_state(self):
        reader = User.objects.create_user(username="reader", password="x")
        assign_perm("read_corpus", reader, self.corpus)
        context = SimpleNamespace(user=reader)
        row = Annotation(corpus_id=self.corpus.pk)
        operation = OperationType.MUTATION

        self.assertEqual(self.corpus_of(row, context, operation), self.corpus)
        set_permissions_for_obj_to_user(reader, self.corpus, [])
        self.assertIsNone(self.corpus_of(row, context, operation))

    def test_an_id_that_was_assigned_as_text_finds_its_row(self):
        rows = [Annotation(pk=1, corpus_id=str(self.corpus.pk)), Annotation(pk=2)]
        for listed in (False, True):
            with self.subTest(listed=listed):
                if listed:
                    as_page(rows)
                context = SimpleNamespace(user=self.owner)
                self.assertEqual(
                    [self.corpus_of(row, context) for row in rows], [self.corpus, None]
                )
        self.assertIsNone(self.corpus_of(Annotation(corpus_id="x"), context))


class PageTests(SimpleTestCase):
    """The shared answers themselves, without a database."""

    @staticmethod
    def info(user_pk):
        return SimpleNamespace(context=SimpleNamespace(user=User(pk=user_pk)))

    def test_one_load_answers_for_every_row_of_a_viewer(self):
        rows = as_page([Corpus(pk=1), Corpus(pk=2), Corpus(pk=3)])
        loads = []

        def load(listed):
            loads.append([row.pk for row in listed])
            return {row.pk: row.pk * 10 for row in listed if row.pk != 3}

        for viewer in (7, 8):
            answers = [
                answer_for_page(row, self.info(viewer), "tens", load) for row in rows
            ]
            self.assertEqual(answers, [10, 20, None])
        self.assertEqual(loads, [[1, 2, 3], [1, 2, 3]])

    def test_a_row_on_its_own_answers_for_itself(self):
        row = Corpus(pk=1)

        self.assertEqual(listed_with(row), [row])
        self.assertEqual(
            answer_for_page(row, self.info(7), "pk", lambda rows: {1: len(rows)}), 1
        )

    def test_models_with_equal_keys_and_plain_values_stay_apart(self):
        corpus, document = Corpus(pk=1), Document(pk=1)

        self.assertEqual(as_page([corpus, "text", document])[1], "text")
        self.assertEqual(listed_with(corpus), [corpus])
        self.assertEqual(listed_with(document), [document])

    def test_a_page_does_not_keep_its_rows_alive(self):
        gc.disable()
        self.addCleanup(gc.enable)
        rows = as_page([Corpus(pk=1), Corpus(pk=2)])
        survivor, other = rows[0], weakref.ref(rows[1])
        del rows

        self.assertIsNone(other())
        self.assertEqual(listed_with(survivor), [survivor])

    def test_a_pickled_row_stands_on_its_own(self):
        row, _ = as_page([Corpus(pk=1), Corpus(pk=2)])
        copy = pickle.loads(pickle.dumps(row))
        self.assertEqual(listed_with(copy), [row])

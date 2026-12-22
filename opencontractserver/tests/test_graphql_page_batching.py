"""A list resolves its per-row fields together, and row by row the answers match."""

import gc
import weakref
from types import SimpleNamespace

from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from config.graphql.core.pages import answer_for_page, as_page, listed_with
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
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id

THREAD = """
  query ($id: ID!) {
    conversation(id: $id) {
      allMessages {
        content
        creator { id }
        agentConfiguration { name }
        parentMessage { content }
      }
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

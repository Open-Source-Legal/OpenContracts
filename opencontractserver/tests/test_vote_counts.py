"""The vote counts of messages and threads: what is stored, and what a vote answers.

The frontend puts the counts of the answer into its cache, so they have to be the ones
after the vote. ``test_corpus_voting.py`` has the votes on a corpus.
"""

import importlib
from typing import Any

from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.test import (
    RequestFactory,
    TestCase,
    TransactionTestCase,
    skipUnlessDBFeature,
)

from config.graphql.schema import schema
from config.graphql.testing import Client
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationVote,
    MessageVote,
)
from opencontractserver.conversations.services import DiscussionVoteService
from opencontractserver.corpuses.models import Corpus
from opencontractserver.tests.helpers import run_while_uncommitted
from opencontractserver.utils.ids import to_global_id

User = get_user_model()

# What is voted on: its type, the mutations and the name of their argument.
MESSAGE = ("MessageType", "voteMessage", "removeVote", "messageId")
THREAD = (
    "ConversationType",
    "voteConversation",
    "removeConversationVote",
    "conversationId",
)


class _WithSubjects:
    """A message and a thread of ``author``, and two people who can vote on them."""

    def setUp(self):
        self.author, self.voter, self.other = (
            User.objects.create_user(username=name, password="x")
            for name in ("count_author", "count_voter", "count_other")
        )
        corpus = Corpus.objects.create(title="C", creator=self.author, is_public=True)
        self.thread = Conversation.objects.create(
            title="T",
            conversation_type="thread",
            chat_with_corpus=corpus,
            creator=self.author,
        )
        self.message = ChatMessage.objects.create(
            conversation=self.thread,
            msg_type="HUMAN",
            content="Hello",
            creator=self.author,
        )
        self.subjects = ((MESSAGE, self.message), (THREAD, self.thread))

    def stored(self, row):
        row = type(row).all_objects.get(pk=row.pk)
        return row.upvote_count, row.downvote_count


class VoteCountsTests(_WithSubjects, TestCase):
    def send(self, user, kind, row, vote_type=None):
        """Vote, or take the vote back. The counts in the answer, and the own vote."""
        type_name, vote, remove, argument = kind
        arguments = f'{argument}: "{to_global_id(type_name, row.pk)}"'
        if vote_type:
            arguments += f', voteType: "{vote_type}"'
        name = vote if vote_type else remove
        request: Any = RequestFactory().post("/graphql/")
        request.user = user
        result = Client(schema).execute(
            f"mutation {{ {name}({arguments}) "
            "{ ok message obj { upvoteCount downvoteCount userVote } } }",
            context_value=request,
        )
        self.assertIsNone(result.get("errors"))
        answer = result["data"][name]
        self.assertTrue(answer["ok"], answer["message"])
        obj = answer["obj"]
        return (obj["upvoteCount"], obj["downvoteCount"]), obj["userVote"]

    def test_the_answer_has_the_counts_after_the_vote(self):
        steps = (
            ("upvote", (1, 0), "UPVOTE"),
            ("upvote", (1, 0), "UPVOTE"),
            ("downvote", (0, 1), "DOWNVOTE"),
            ("upvote", (1, 0), "UPVOTE"),
            (None, (0, 0), None),
            (None, (0, 0), None),
        )
        for kind, row in self.subjects:
            for step, (vote_type, counts, own) in enumerate(steps):
                with self.subTest(kind=kind[0], step=step, vote=vote_type):
                    answer = self.send(self.voter, kind, row, vote_type)
                    self.assertEqual(answer, (counts, own))
                    self.assertEqual(self.stored(row), counts)

    def test_the_votes_of_everybody_are_counted(self):
        for kind, row in self.subjects:
            with self.subTest(kind=kind[0]):
                self.send(self.voter, kind, row, "upvote")
                second = self.send(self.other, kind, row, "upvote")
                self.assertEqual(second, ((2, 0), "UPVOTE"))
                changed = self.send(self.other, kind, row, "downvote")
                self.assertEqual(changed, ((1, 1), "DOWNVOTE"))
                taken_back = self.send(self.voter, kind, row)
                self.assertEqual(taken_back, ((0, 1), None))

    def test_a_vote_goes_with_the_account_that_cast_it(self):
        for kind, row in self.subjects:
            self.send(self.voter, kind, row, "upvote")
            self.send(self.other, kind, row, "upvote")
        self.voter.delete()
        for kind, row in self.subjects:
            with self.subTest(kind=kind[0]):
                self.assertEqual(self.stored(row), (1, 0))

    def test_what_was_voted_on_can_be_deleted(self):
        for kind, row in self.subjects:
            self.send(self.voter, kind, row, "upvote")
        self.message.delete()
        self.thread.delete()
        self.assertFalse(MessageVote.objects.exists())
        self.assertFalse(ConversationVote.objects.exists())

    def test_whoever_started_a_thread_with_votes_can_be_deleted(self):
        self.send(self.voter, THREAD, self.thread, "upvote")
        self.author.delete()
        self.assertFalse(Conversation.all_objects.exists())

    def test_a_vote_does_not_edit_a_thread(self):
        before = Conversation.objects.get(pk=self.thread.pk)
        self.send(self.voter, THREAD, self.thread, "upvote")
        after = Conversation.objects.get(pk=self.thread.pk)
        self.assertEqual(
            (after.modified, after.updated_at), (before.modified, before.updated_at)
        )

    def test_the_migration_counts_earlier_votes_on_threads(self):
        removed = Conversation.objects.create(
            title="R", conversation_type="thread", creator=self.author
        )
        for thread, voter, vote_type in (
            (self.thread, self.voter, "upvote"),
            (self.thread, self.other, "downvote"),
            (removed, self.voter, "upvote"),
        ):
            ConversationVote.objects.create(
                conversation=thread, creator=voter, vote_type=vote_type
            )
        # As it was when nothing counted them.
        Conversation.all_objects.update(upvote_count=0, downvote_count=0)
        removed.deleted_at = removed.created
        removed.save(update_fields=["deleted_at"])

        migration = importlib.import_module(
            "opencontractserver.conversations.migrations.0022_count_votes_on_threads"
        )
        # SQLite does not let a schema editor be entered in the transaction of a test.
        migration.count_votes(apps, connection.schema_editor())
        self.assertEqual(self.stored(self.thread), (1, 1))
        self.assertEqual(self.stored(removed), (1, 0))


@skipUnlessDBFeature("has_select_for_update")
class VotesAtTheSameTimeTests(_WithSubjects, TransactionTestCase):
    def test_both_are_counted(self):
        """The second vote is cast before the first is committed, as in two requests."""
        for vote, row in (
            (DiscussionVoteService.vote_on_message, self.message),
            (DiscussionVoteService.vote_on_thread, self.thread),
        ):

            def second():
                with transaction.atomic():
                    return vote(self.other, row.pk, "upvote").value

            with self.subTest(vote=vote.__name__):
                answer = run_while_uncommitted(
                    lambda: vote(self.voter, row.pk, "upvote"), second
                ).subject
                self.assertEqual(self.stored(row), (2, 0))
                self.assertEqual((answer.upvote_count, answer.downvote_count), (2, 0))

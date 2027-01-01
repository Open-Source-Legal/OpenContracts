"""The numbers of a corpus are those of the threads that its readers can open."""

from importlib import import_module

from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.test import override_settings
from walls import barriers

from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
    MessageVote,
    VoteType,
)
from opencontractserver.corpuses.models import Corpus, CorpusEngagementMetrics
from opencontractserver.documents.models import Document
from opencontractserver.tasks.corpus_tasks import update_corpus_engagement_metrics
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.permissioning.test_private_names import NamesTestCase
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)

SHOWN = """
    query ($id: ID!) {
        corpus(id: $id) {
            engagementMetrics {
                totalThreads totalMessages uniqueContributors totalUpvotes
            }
        }
    }
"""


class EngagementCountTests(NamesTestCase):
    writers: list[User]
    opened: Document
    general: Conversation
    about_open: Conversation
    about_lease: Conversation

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.writers = [User.objects.create_user(f"writer-{n}") for n in range(4)]
        grant(cls.colleague, cls.corpus, [P.READ])
        cls.opened = cls.file(cls.corpus, "Brochure", cls.owner)
        Document.objects.filter(pk=cls.opened.pk).update(is_public=True)
        cls.general = cls.discuss(cls.writers[0])
        cls.about_open = cls.discuss(cls.writers[1], chat_with_document=cls.opened)
        # Reading the corpus is not enough for this one.
        cls.about_lease = cls.discuss(cls.writers[2], chat_with_document=cls.document)

    @classmethod
    def discuss(cls, writer, **fields):
        thread = Conversation.objects.create(
            title="Rent",
            chat_with_corpus=cls.corpus,
            conversation_type=ConversationTypeChoices.THREAD,
            creator=cls.owner,
            **fields,
        )
        message = ChatMessage.objects.create(
            conversation=thread, msg_type="HUMAN", content="Hello", creator=writer
        )
        MessageVote.objects.create(
            message=message, vote_type=VoteType.UPVOTE, creator=cls.owner
        )
        return thread

    def counted(self):
        return update_corpus_engagement_metrics(self.corpus.pk)["metrics"]

    def assert_counts_are_what_is_visible_to(self, user):
        threads = Conversation.objects.visible_to_user(user).filter(
            chat_with_corpus=self.corpus, conversation_type="thread"
        )
        messages = ChatMessage.objects.visible_to_user(user).filter(
            conversation__in=threads
        )
        counts = self.counted()
        self.assertEqual(
            (
                counts["total_threads"],
                counts["active_threads"],
                counts["total_messages"],
                counts["messages_last_7_days"],
                counts["messages_last_30_days"],
                counts["unique_contributors"],
                counts["active_contributors_30_days"],
                counts["total_upvotes"],
            ),
            (
                threads.count(),
                threads.filter(is_locked=False).count(),
                *[messages.count()] * 3,
                *[messages.values("creator").distinct().count()] * 2,
                MessageVote.objects.filter(message__in=messages).count(),
            ),
        )
        return counts["total_threads"]

    def test_a_thread_about_a_closed_document_is_left_out(self):
        self.assertEqual(self.assert_counts_are_what_is_visible_to(self.colleague), 2)
        shown = execute_as(self.colleague, SHOWN, id=self.gid(self.corpus))
        self.assertEqual(
            shown["corpus"]["engagementMetrics"],
            {
                "totalThreads": 2,
                "totalMessages": 2,
                "uniqueContributors": 2,
                "totalUpvotes": 2,
            },
        )

    def test_a_public_thread_counts_whatever_it_is_about(self):
        Conversation.objects.filter(pk=self.about_lease.pk).update(is_public=True)
        self.assertEqual(self.assert_counts_are_what_is_visible_to(self.colleague), 3)

    def test_visitors_of_a_public_corpus(self):
        Corpus.objects.filter(pk=self.corpus.pk).update(is_public=True)
        self.assertEqual(self.assert_counts_are_what_is_visible_to(AnonymousUser()), 2)

    def test_a_vote_for_a_deleted_message_is_left_out(self):
        message = self.general.chat_messages.get()
        message.soft_delete_message(self.owner)
        self.assertEqual(self.assert_counts_are_what_is_visible_to(self.colleague), 2)

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_what_a_wall_closes_to_some_is_not_counted_for_anybody(self):
        for around, left in (
            (self.about_open, 1),
            (self.opened, 1),
            (self.general.chat_messages.get(), 2),
        ):
            with self.subTest(around=around):
                wall = barriers.screen("Deal", [self.colleague], [around])
                self.assertEqual(
                    self.assert_counts_are_what_is_visible_to(self.colleague), left
                )
                wall.delete()
        self.assertEqual(self.assert_counts_are_what_is_visible_to(self.colleague), 2)

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_legal_hold_changes_no_number(self):
        barriers.hold(
            "Defect", [self.about_open], ["conversations.update_conversation"]
        )
        self.assertEqual(self.assert_counts_are_what_is_visible_to(self.colleague), 2)

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_wall_around_the_corpus_leaves_the_numbers_to_the_others(self):
        """Whoever is behind it does not see the corpus, nor what is shown with it."""
        barriers.screen("Deal", [self.writers[3]], [self.corpus])
        self.assertEqual(self.assert_counts_are_what_is_visible_to(self.colleague), 2)

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_wall_that_closes_the_discussions_of_an_open_corpus(self):
        names = ["conversations.read_conversation"]
        barriers.screen("Deal", [self.colleague], [self.corpus], names)
        self.assertTrue(self.corpus.user_can(self.colleague, P.READ))
        self.assertEqual(self.assert_counts_are_what_is_visible_to(self.colleague), 0)

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_wall_closes_what_it_names(self):
        """Wherever it stands, the thread or the messages in it."""
        for around, name, threads in (
            (self.corpus, "annotations.read_note", 2),
            (self.corpus, "conversations.read_chatmessage", 2),
            (self.corpus, "documents.read_document", 1),
            (self.opened, "annotations.read_note", 2),
            (self.opened, "conversations.read_chatmessage", 2),
            (self.opened, "conversations.read_conversation", 1),
            (self.about_open, "conversations.read_chatmessage", 2),
        ):
            with self.subTest(around=around, name=name):
                wall = barriers.screen("Deal", [self.colleague], [around], [name])
                self.assertEqual(
                    self.assert_counts_are_what_is_visible_to(self.colleague), threads
                )
                wall.delete()

    def test_an_upgrade_drops_the_numbers_of_corpuses_with_threads_about_documents(
        self,
    ):
        other = self.make_corpus("Other", self.owner)
        Conversation.objects.create(
            title="Rent",
            chat_with_corpus=other,
            conversation_type=ConversationTypeChoices.THREAD,
            creator=self.owner,
        )
        for corpus in (self.corpus, other):
            update_corpus_engagement_metrics(corpus.pk)
        migration = import_module(
            "opencontractserver.corpuses.migrations.0066_recount_engagement"
        )
        migration.drop_former_counts(apps, connection.schema_editor())
        self.assertEqual(CorpusEngagementMetrics.objects.get().corpus, other)
        shown = execute_as(self.colleague, SHOWN, id=self.gid(self.corpus))
        self.assertIsNone(shown["corpus"]["engagementMetrics"])

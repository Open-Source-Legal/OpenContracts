"""Who takes part in a chat or a thread, and who hears about it."""

from django.contrib.auth.models import AnonymousUser
from django.test import TestCase
from django.utils import timezone

from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    CorpusModerator,
    ModerationAction,
)
from opencontractserver.conversations.services import ConversationService
from opencontractserver.corpuses.models import Corpus
from opencontractserver.shared.services.authorization.discussions import (
    moderation_history,
)
from opencontractserver.tests.helpers import execute_as
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)

UPDATE_MESSAGE = """
    mutation ($id: ID!, $content: String!) {
        updateMessage(messageId: $id, content: $content) { ok message }
    }
"""
MODERATE = """
    mutation ($id: String!) {
        %s(conversationId: $id) { ok message obj { title isLocked } }
    }
"""
MODERATION_OVERVIEW = """
    query ($corpus: ID!) {
        moderationActions(corpusId: $corpus) { edges { node { actionType } } }
        moderationMetrics(corpusId: $corpus) { totalActions actionsByType }
    }
"""


class DiscussionCase(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="corpus-owner")
        self.member = User.objects.create_user(username="member")
        self.corpus = Corpus.objects.create(title="Matter", creator=self.owner)
        grant(self.member, self.corpus, [P.READ])
        self.agent = AgentConfiguration.objects.create(
            name="Helper",
            system_instructions="Help",
            scope="GLOBAL",
            creator=self.owner,
        )

    def discussion(self, creator, kind, **fields):
        return Conversation.objects.create(
            title="Strategy",
            creator=creator,
            chat_with_corpus=self.corpus,
            conversation_type=kind,
            **fields,
        )

    def say(self, conversation, user, content="Hello", **fields):
        return ChatMessage.objects.create(
            conversation=conversation,
            creator=user,
            msg_type="HUMAN",
            content=content,
            **fields,
        )

    def edit(self, user, message, content="Edited"):
        return execute_as(
            user,
            UPDATE_MESSAGE,
            id=to_global_id("MessageType", message.pk),
            content=content,
        )["updateMessage"]


class ChatOwnershipTests(DiscussionCase):
    """A chat belongs to the person who started it, whatever it is about."""

    def setUp(self):
        super().setUp()
        self.chat = self.discussion(self.member, "chat")
        self.question = self.say(self.chat, self.member, "Our floor is 2M")

    def test_corpus_owner_and_moderator_do_not_moderate_chats(self):
        moderator = User.objects.create_user(username="moderator")
        CorpusModerator.objects.create(
            corpus=self.corpus,
            user=moderator,
            permissions=["lock_threads", "edit_messages", "delete_messages"],
            creator=self.owner,
        )
        for user in (self.owner, moderator):
            with self.subTest(user=user.username):
                self.assertFalse(self.chat.can_moderate(user))
                for name in ("lockThread", "pinThread"):
                    data = execute_as(
                        user,
                        MODERATE % name,
                        id=to_global_id("ConversationType", self.chat.pk),
                    )[name]
                    self.assertFalse(data["ok"])
                    self.assertIsNone(data["obj"])
                deleted = ConversationService.moderate(
                    user, self.chat.pk, "soft_delete_thread"
                )
                self.assertFalse(deleted.ok)
        self.chat.refresh_from_db()
        self.assertFalse(self.chat.is_locked)
        self.assertIsNone(self.chat.deleted_at)

    def test_chat_moderation_stays_out_of_the_corpus_history(self):
        thread = self.discussion(self.member, "thread")
        for conversation in (self.chat, thread):
            conversation.lock(self.member, "Done")
        listed = moderation_history(ModerationAction.objects.all(), self.owner)
        self.assertEqual(
            set(listed.values_list("conversation_id", flat=True)), {thread.pk}
        )

    def test_metrics_count_the_actions_the_history_lists(self):
        thread = self.discussion(self.member, "thread")
        for conversation in (self.chat, thread):
            conversation.lock(self.member, "Done")
        thread.unlock(self.member)
        moderators = [
            User.objects.create_user(username=name) for name in ("first", "second")
        ]
        for moderator in moderators:
            CorpusModerator.objects.create(
                corpus=self.corpus,
                user=moderator,
                permissions=["lock_threads"],
                creator=self.owner,
            )
        # Superusers list the actions on chats too.
        admin = User.objects.create_superuser(username="admin")
        for user, locks in ((self.owner, 1), (moderators[0], 1), (admin, 2)):
            with self.subTest(user=user.username):
                data = execute_as(
                    user,
                    MODERATION_OVERVIEW,
                    corpus=to_global_id("CorpusType", self.corpus.pk),
                )
                self.assertEqual(len(data["moderationActions"]["edges"]), locks + 1)
                self.assertEqual(
                    data["moderationMetrics"],
                    {
                        "totalActions": locks + 1,
                        "actionsByType": {"lock_thread": locks, "unlock_thread": 1},
                    },
                )


class ThreadAccessTests(DiscussionCase):
    def setUp(self):
        super().setUp()
        self.thread = self.discussion(self.owner, "thread")
        self.post = self.say(self.thread, self.member)

    def test_moderator_without_read_acts_but_is_not_shown_the_thread(self):
        moderator = User.objects.create_user(username="moderator")
        CorpusModerator.objects.create(
            corpus=self.corpus,
            user=moderator,
            permissions=["lock_threads"],
            creator=self.owner,
        )
        result = ConversationService.moderate(moderator, self.thread.pk, "lock", "")
        self.assertTrue(result.ok)
        self.assertIsNone(result.value)
        self.thread.refresh_from_db()
        self.assertTrue(self.thread.is_locked)
        # A reader gets the updated thread back, as before.
        shown = execute_as(
            self.owner,
            MODERATE % "unlockThread",
            id=to_global_id("ConversationType", self.thread.pk),
        )["unlockThread"]
        self.assertEqual(shown["obj"], {"title": "Strategy", "isLocked": False})

    def test_moderation_mutations_report_the_outcome(self):
        def moderate(name, thread_id):
            return execute_as(self.owner, MODERATE % name, id=thread_id)[name]

        thread_id = to_global_id("ConversationType", self.thread.pk)
        for name, pinned in (("pinThread", True), ("unpinThread", False)):
            self.assertTrue(moderate(name, thread_id)["ok"])
            self.thread.refresh_from_db()
            self.assertEqual(self.thread.is_pinned, pinned)
        failed = moderate("lockThread", to_global_id("ConversationType", "x"))
        self.assertFalse(failed["ok"])
        self.assertIn("Failed to lock conversation", failed["message"])

    def test_the_reason_can_be_omitted_or_null(self):
        thread_id = to_global_id("ConversationType", self.thread.pk)
        for name, id_type in (("lockThread", "String"), ("restoreThread", "ID")):
            for reason in ("", ", reason: null"):
                with self.subTest(name=name, reason=reason):
                    data = execute_as(
                        self.owner,
                        "mutation ($id: %s!) { %s(conversationId: $id%s) { ok message } }"
                        % (id_type, name, reason),
                        id=thread_id,
                    )[name]
                    self.assertTrue(data["ok"], data["message"])
        logged = ModerationAction.objects.filter(conversation=self.thread)
        self.assertEqual(list(logged.values_list("reason", flat=True)), [""] * 4)


class LinkPreviewTests(DiscussionCase):
    QUERY = """
        query ($user: String!, $corpus: String!, $thread: String!) {
            ogThreadMetadata(
                userSlug: $user, corpusSlug: $corpus, threadId: $thread
            ) { title messageCount }
        }
    """

    def test_only_what_a_visitor_can_open_is_previewed(self):
        Corpus.objects.filter(pk=self.corpus.pk).update(is_public=True)
        shown = {"title": "Strategy", "messageCount": 1}
        for kind, expected in (("thread", shown), ("chat", None)):
            with self.subTest(kind=kind):
                item = self.discussion(self.member, kind)
                self.say(item, self.member)
                self.say(item, self.member, deleted_at=timezone.now())
                data = execute_as(
                    AnonymousUser(),
                    self.QUERY,
                    user=self.owner.slug,
                    corpus=self.corpus.slug,
                    thread=str(item.pk),
                )
                self.assertEqual(data["ogThreadMetadata"], expected)

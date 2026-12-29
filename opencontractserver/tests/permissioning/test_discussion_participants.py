"""Who takes part in a chat or a thread, and who hears about it."""

from unittest.mock import AsyncMock, patch

from django.contrib.auth.models import AnonymousUser, Group
from django.db import connection, transaction
from django.db.models import QuerySet
from django.test import TestCase, override_settings
from django.utils import timezone
from walls import barriers
from walls.shortcuts import assign_perm

from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.badges.models import Badge
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    CorpusModerator,
    ModerationAction,
)
from opencontractserver.conversations.services import ConversationService
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import CorpusService
from opencontractserver.documents.models import Document
from opencontractserver.llms.agents.core_agents import FinalEvent
from opencontractserver.mcp.tools import list_threads
from opencontractserver.notifications.models import Notification
from opencontractserver.shared.services.authorization.discussions import (
    moderation_history,
)
from opencontractserver.shared.services.base import BaseService
from opencontractserver.tasks.agent_tasks import generate_agent_response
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
DELETE = {
    "deleteConversation": """
        mutation ($id: String!) {
            deleteConversation(conversationId: $id) { ok message }
        }
    """,
    "deleteMessage": """
        mutation ($id: ID!) { deleteMessage(messageId: $id) { ok message } }
    """,
}
MODERATION_OVERVIEW = """
    query ($corpus: ID!) {
        moderationActions(corpusId: $corpus) { edges { node { actionType } } }
        moderationMetrics(corpusId: $corpus) { totalActions actionsByType }
    }
"""


async def answer(*args, **kwargs):
    """Stands in for the stream of an agent."""
    yield FinalEvent(accumulated_content="Rent is 10", content="Rent is 10")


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

    def test_only_the_participant_edits_a_chat_message(self):
        with patch(
            "opencontractserver.tasks.agent_tasks"
            ".trigger_agent_responses_for_message.delay"
        ) as trigger:
            with self.captureOnCommitCallbacks(execute=True):
                refused = self.edit(
                    self.owner, self.question, f"[@h](/agents/{self.agent.slug}) recap"
                )
        self.assertFalse(refused["ok"])
        trigger.assert_not_called()
        self.question.refresh_from_db()
        self.assertEqual(self.question.content, "Our floor is 2M")
        self.assertTrue(self.edit(self.member, self.question)["ok"])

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
        admin = User.objects.create_superuser(username="site-admin")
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

    def test_author_edits_while_the_thread_is_readable(self):
        self.assertTrue(self.edit(self.member, self.post)["ok"])
        grant(self.member, self.corpus, [])
        with patch(
            "opencontractserver.tasks.agent_tasks"
            ".trigger_agent_responses_for_message.delay"
        ) as trigger:
            with self.captureOnCommitCallbacks(execute=True):
                refused = self.edit(
                    self.member, self.post, f"[@h](/agents/{self.agent.slug}) recap"
                )
        self.assertFalse(refused["ok"])
        trigger.assert_not_called()
        self.post.refresh_from_db()
        self.assertEqual(self.post.content, "Edited")

    def test_unseen_and_missing_messages_look_the_same(self):
        grant(self.member, self.corpus, [])
        refused = self.edit(self.member, self.post)
        self.post.pk = 999_999_999
        self.assertEqual(refused, self.edit(self.member, self.post))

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

    def test_replies_notify_current_readers_only(self):
        Notification.objects.all().delete()
        other = User.objects.create_user(username="other-member")
        grant(other, self.corpus, [P.READ])
        self.say(self.thread, other)
        Notification.objects.all().delete()
        grant(self.member, self.corpus, [])

        self.say(self.thread, self.owner, "We settle at 4.2M", parent_message=self.post)
        self.assertFalse(Notification.objects.filter(recipient=self.member).exists())
        self.assertTrue(Notification.objects.filter(recipient=other).exists())

        grant(self.member, self.corpus, [P.READ])
        self.say(self.thread, self.owner, "Welcome back", parent_message=self.post)
        self.assertTrue(Notification.objects.filter(recipient=self.member).exists())

    def test_mentions_reach_readers_only(self):
        Notification.objects.all().delete()
        outsider = User.objects.create_user(username="outsider")
        self.say(
            self.thread, self.owner, f"@{outsider.username} @{self.member.username}"
        )
        mentioned = Notification.objects.filter(notification_type="MENTION")
        self.assertEqual(
            set(mentioned.values_list("recipient_id", flat=True)), {self.member.pk}
        )

    def test_deactivated_users_are_not_notified(self):
        User.objects.filter(pk=self.member.pk).update(is_active=False)
        Notification.objects.all().delete()
        self.say(
            self.thread,
            self.owner,
            f"@{self.member.username}",
            parent_message=self.post,
        )
        self.assertFalse(Notification.objects.filter(recipient=self.member).exists())

    def test_agent_does_not_answer_for_someone_who_lost_access(self):
        """Authors keep their thread, but not the corpus or document it is about."""
        grant(self.member, self.corpus, [])
        document = Document.objects.create(title="Doc", creator=self.owner)
        about_document = Conversation.objects.create(
            creator=self.member, conversation_type="thread", chat_with_document=document
        )
        for question in (
            self.post,
            self.say(self.discussion(self.member, "thread"), self.member),
            self.say(about_document, self.member),
        ):
            with patch("opencontractserver.llms.api.agents") as agents:
                result = generate_agent_response.apply(
                    args=(question.pk, self.agent.pk, self.member.pk)
                ).result
            self.assertEqual(result["status"], "error")
            self.assertEqual(agents.mock_calls, [])
            self.assertEqual(question.conversation.chat_messages.count(), 1)

    def test_agent_answers_about_what_the_conversation_is_on(self):
        document = Document.objects.create(title="Doc", creator=self.owner)
        for fields, builder in (
            ({"chat_with_corpus": self.corpus}, "for_corpus"),
            ({"chat_with_document": document}, "for_document"),
            ({}, None),
        ):
            thread = Conversation.objects.create(
                title="T", creator=self.owner, conversation_type="thread", **fields
            )
            question = self.say(thread, self.owner)
            with self.subTest(builder=builder), patch(
                "opencontractserver.llms.api.agents.for_corpus", AsyncMock()
            ) as for_corpus, patch(
                "opencontractserver.llms.api.agents.for_document", AsyncMock()
            ) as for_document:
                for mock in (for_corpus, for_document):
                    mock.return_value.stream = answer
                generate_agent_response.apply(
                    args=(question.pk, self.agent.pk, self.owner.pk)
                )
                self.assertEqual(for_corpus.called, builder == "for_corpus")
                self.assertEqual(for_document.called, builder == "for_document")
                self.assertIn(
                    "Rent is 10" if builder else "not attached to a corpus",
                    question.replies.get().content,
                )

    def test_filter_readers_matches_can_read(self):
        outsider = User.objects.create_user(username="outsider")
        inactive = User.objects.create_user(username="inactive", is_active=False)
        everyone = [self.owner.pk, self.member.pk, outsider.pk, inactive.pk]
        self.assertEqual(
            ConversationService.filter_readers(self.thread, everyone),
            {self.owner.pk, self.member.pk},
        )
        Corpus.objects.filter(pk=self.corpus.pk).update(is_public=True)
        self.assertEqual(
            ConversationService.filter_readers(
                Conversation.objects.get(pk=self.thread.pk), everyone
            ),
            {self.owner.pk, self.member.pk, outsider.pk},
        )


class DeletionTests(DiscussionCase):
    """Taking back one's own work is no moderation. Removing someone else's is."""

    def setUp(self):
        super().setUp()
        self.moderator = User.objects.create_user(username="moderator")
        grant(self.moderator, self.corpus, [P.READ])
        CorpusModerator.objects.create(
            corpus=self.corpus,
            user=self.moderator,
            permissions=["delete_threads", "delete_messages"],
            creator=self.owner,
        )
        self.thread = self.discussion(self.member, "thread")
        self.post = self.say(self.thread, self.member)

    def delete(self, user, row):
        name, kind = (
            ("deleteConversation", "ConversationType")
            if isinstance(row, Conversation)
            else ("deleteMessage", "MessageType")
        )
        outcome = execute_as(user, DELETE[name], id=to_global_id(kind, row.pk))[name]
        row.refresh_from_db(from_queryset=type(row).all_objects)
        self.assertEqual(outcome["ok"], row.deleted_at is not None)
        return outcome["ok"]

    def recorded(self):
        """Who is on record for what, oldest first, and who was told."""
        actions = ModerationAction.objects.order_by("pk")
        told = Notification.objects.filter(
            notification_type__in=["MESSAGE_DELETED", "THREAD_DELETED"]
        )
        return (
            list(actions.values_list("moderator__username", "action_type")),
            set(told.values_list("recipient__username", flat=True)),
        )

    def test_a_moderator_is_on_record(self):
        for user in (self.owner, self.moderator):
            with self.subTest(user.username):
                ModerationAction.objects.all().delete()
                thread = self.discussion(self.member, "thread")
                self.assertTrue(self.delete(user, self.say(thread, self.member)))
                self.assertTrue(self.delete(user, thread))
                self.assertEqual(
                    self.recorded(),
                    (
                        [
                            (user.username, "delete_message"),
                            (user.username, "delete_thread"),
                        ],
                        {"member"},
                    ),
                )

    def test_whoever_started_the_thread_moderates_the_replies(self):
        reply = self.say(self.thread, self.owner)
        self.assertTrue(self.delete(self.member, reply))
        self.assertEqual(
            self.recorded(), ([("member", "delete_message")], {"corpus-owner"})
        )

    def test_authors_leave_no_record(self):
        own = self.say(self.thread, self.owner)  # also moderates the thread
        for user, row in (
            (self.owner, own),
            (self.member, self.post),
            (self.member, self.thread),
        ):
            self.assertTrue(self.delete(user, row))
        self.assertEqual(self.recorded(), ([], set()))

    def test_neither_reading_nor_another_power_is_enough(self):
        CorpusModerator.objects.update(permissions=["lock_threads"])
        reader = User.objects.create_user(username="reader")
        grant(reader, self.corpus, [P.READ])
        outsider = User.objects.create_user(username="outsider")
        for user in (reader, outsider, self.moderator):
            for row in (self.thread, self.post):
                with self.subTest(user=user.username, row=row):
                    self.assertFalse(self.delete(user, row))
        self.assertEqual(self.recorded(), ([], set()))

    def test_a_grant_to_delete_is_no_way_around_the_record(self):
        CorpusModerator.objects.all().delete()
        for row in (self.post, self.thread):
            grant(self.moderator, row, [P.READ, P.DELETE])
            self.assertTrue(self.delete(self.moderator, row))
        self.assertEqual(
            self.recorded(),
            (
                [("moderator", "delete_message"), ("moderator", "delete_thread")],
                {"member"},
            ),
        )

    def test_nothing_is_removed_without_its_record(self):
        for row in (self.post, self.thread):
            with (
                self.subTest(row=row),
                patch.object(
                    ModerationAction.objects, "create", side_effect=RuntimeError
                ),
            ):
                self.assertFalse(self.delete(self.moderator, row))

    def test_a_notification_that_fails_undoes_nothing(self):
        # Migrations make badges, one of them for the first message of a user.
        Badge.objects.all().delete()
        insert = QuerySet._insert  # type: ignore[attr-defined]
        failed: list[str] = []

        def refuse_notifications(queryset, objs, *args, **kwargs):
            if queryset.model is Notification:
                failed.extend(row.notification_type for row in objs)
                with connection.cursor() as cursor:
                    cursor.execute("SELECT no_such_column")
            return insert(queryset, objs, *args, **kwargs)

        earlier = self.say(self.thread, self.moderator)
        with patch.object(QuerySet, "_insert", refuse_notifications):
            with transaction.atomic():
                reply = ChatMessage.objects.create(
                    conversation=self.thread,
                    msg_type="HUMAN",
                    content="@member See the exhibit",
                    parent_message=self.post,
                    creator=self.owner,
                )
            self.assertTrue(ChatMessage.objects.filter(pk=reply.pk).exists())
            self.assertTrue(self.delete(self.owner, earlier))
        self.assertEqual(self.recorded(), ([("corpus-owner", "delete_message")], set()))
        self.assertEqual(
            set(failed), {"REPLY", "THREAD_REPLY", "MENTION", "MESSAGE_DELETED"}
        )

    def test_only_the_first_of_two_deletions_counts(self):
        """The other one starts while the row is still there."""
        for row in (self.post, self.thread):
            find = ConversationService.get_or_none

            def removed_meanwhile(model, *args, **kwargs):
                found = find(model, *args, **kwargs)
                assert found is not None
                model.objects.filter(pk=found.pk).update(deleted_at=timezone.now())
                return found

            with (
                self.subTest(row=row),
                patch.object(ConversationService, "get_or_none", removed_meanwhile),
            ):
                result = ConversationService.delete(self.owner, type(row), row.pk)
                self.assertEqual(result.error, ConversationService.NOT_FOUND)
        self.assertEqual(self.recorded(), ([], set()))

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_nobody_deletes_behind_a_wall(self):
        users = [self.owner, self.moderator, self.member]
        barriers.screen("Conflict", users, [self.corpus])
        for user in users:
            for row in (self.post, self.thread):
                with self.subTest(user=user.username, row=row):
                    self.assertFalse(self.delete(user, row))

    def roll_back(self, user, action):
        """Whether ``user`` could, and whether the post is there afterwards."""
        outcome = execute_as(
            user,
            """mutation ($id: ID!) {
                rollbackModerationAction(actionId: $id) { ok message }
            }""",
            id=to_global_id("ModerationActionType", action.pk),
        )["rollbackModerationAction"]
        there = ChatMessage.objects.filter(pk=self.post.pk).exists()
        return outcome["ok"], there

    def test_the_record_can_be_rolled_back(self):
        self.assertTrue(self.delete(self.moderator, self.post))
        action = ModerationAction.objects.get()
        self.assertEqual(self.roll_back(self.moderator, action), (True, True))

    def test_an_old_record_does_not_bring_back_what_was_removed_since(self):
        self.assertTrue(self.delete(self.moderator, self.post))
        action = ModerationAction.objects.get()
        self.assertEqual(self.roll_back(self.moderator, action), (True, True))
        self.assertEqual(self.roll_back(self.moderator, action), (False, True))
        self.assertTrue(self.delete(self.member, self.post))
        self.assertEqual(self.roll_back(self.moderator, action), (False, False))
        self.assertEqual(ModerationAction.objects.count(), 2)

    def test_starting_a_thread_does_not_undo_a_removal_from_it(self):
        """The member started the thread, so they can moderate it."""
        self.assertTrue(self.delete(self.moderator, self.post))
        action = ModerationAction.objects.get()
        self.assertEqual(self.roll_back(self.member, action), (False, False))
        self.assertEqual(self.roll_back(self.owner, action), (True, True))
        # They still decide about the posts of others.
        self.post = self.say(self.thread, self.moderator)
        self.assertTrue(self.delete(self.owner, self.post))
        action = ModerationAction.objects.latest("pk")
        self.assertEqual(self.roll_back(self.member, action), (True, True))
        # The owner of the corpus stands above its moderators.
        self.post = self.say(self.thread, self.owner)
        self.assertTrue(self.delete(self.moderator, self.post))
        action = ModerationAction.objects.latest("pk")
        self.assertEqual(self.roll_back(self.owner, action), (True, True))

    def test_mcp_counts_the_messages_that_are_left(self):
        self.say(self.thread, self.member, "Gone", deleted_at=timezone.now())
        empty = self.discussion(self.member, "thread")
        listed = list_threads(self.corpus.slug, user=self.member)["threads"]
        self.assertEqual(
            {thread["id"]: thread["message_count"] for thread in listed},
            {str(self.thread.pk): 1, str(empty.pk): 0},
        )


class FormerMemberTests(DiscussionCase):
    """Having started a thread does not keep the corpus open."""

    def setUp(self):
        super().setUp()
        self.thread = self.discussion(self.member, "thread")
        # Starting one through the API stores these.
        grant(self.member, self.thread, [P.CRUD])
        self.post = self.say(self.thread, self.member, "Our floor is 2M")
        self.reply = self.say(self.thread, self.owner, "Then we walk away")

    def leave(self):
        grant(self.member, self.corpus, [])

    def sees(self, row, user=None) -> bool:
        user = user or self.member
        listed = type(row).objects.visible_to_user(user).filter(pk=row.pk).exists()
        self.assertEqual(row.user_can(user, P.READ), listed)
        return listed

    def titles(self):
        query = "{ conversations { edges { node { title } } } }"
        edges = execute_as(self.member, query)["conversations"]["edges"]
        return [edge["node"]["title"] for edge in edges]

    def test_the_thread_goes_with_the_corpus(self):
        self.assertTrue(self.sees(self.thread))
        self.assertTrue(self.sees(self.reply))
        self.assertEqual(self.titles(), ["Strategy"])
        self.leave()
        later = self.say(self.thread, self.owner, "New terms")
        for row in (self.thread, self.reply, later):
            self.assertFalse(self.sees(row))
        self.assertEqual(self.titles(), [])
        # One's own words remain, and the thread is there for everyone else.
        self.assertTrue(self.sees(self.post))
        self.assertTrue(self.sees(self.thread, self.owner))
        # Coming back opens it again.
        grant(self.member, self.corpus, [P.READ])
        self.assertTrue(self.sees(self.thread))
        self.assertTrue(self.sees(later))

    def test_neither_do_they_moderate_or_write_in_it(self):
        self.leave()
        for action in ("lock", "pin", "soft_delete_thread"):
            with self.subTest(action):
                self.assertFalse(self.thread.can_moderate(self.member, action))
                refused = ConversationService.moderate(
                    self.member, self.thread.pk, action
                )
                self.assertFalse(refused.ok)
        self.assertFalse(self.thread.user_can(self.member, P.DELETE))
        said = ConversationService.post_message(
            self.member, "Hi", conversation_id=self.thread.pk
        )
        self.assertFalse(said.ok)
        self.thread.refresh_from_db()
        self.assertFalse(self.thread.is_locked)
        self.assertIsNone(self.thread.deleted_at)

    def test_nor_read_what_was_done_in_it(self):
        action = self.thread.lock(self.owner)
        self.assertTrue(self.sees(action))
        self.leave()
        self.assertFalse(self.sees(action))
        self.assertTrue(self.sees(action, self.owner))

    def test_the_document_counts_as_well(self):
        document = Document.objects.create(title="Memo", creator=self.owner)
        grant(self.member, document, [P.READ])
        thread = Conversation.objects.create(
            title="About it",
            creator=self.member,
            chat_with_document=document,
            conversation_type="thread",
        )
        self.assertTrue(self.sees(thread))
        self.assertTrue(thread.can_moderate(self.member, "lock"))
        grant(self.member, document, [])
        self.assertFalse(self.sees(thread))
        self.assertFalse(thread.can_moderate(self.member, "lock"))

    def test_what_has_nothing_to_do_with_the_corpus_stays(self):
        self.leave()
        chat = self.discussion(self.member, "chat")
        alone = Conversation.objects.create(
            title="Ideas", creator=self.member, conversation_type="thread"
        )
        for row in (chat, alone):
            self.assertTrue(self.sees(row))
            self.assertTrue(row.can_moderate(self.member, "lock"))

    def test_a_public_thread_is_no_longer_theirs_to_run(self):
        Conversation.objects.filter(pk=self.thread.pk).update(is_public=True)
        self.thread.refresh_from_db()
        self.assertTrue(self.thread.can_moderate(self.member, "lock"))
        self.assertTrue(self.thread.user_can(self.member, P.DELETE))
        self.leave()
        self.assertTrue(self.sees(self.thread))
        self.assertFalse(self.thread.can_moderate(self.member, "lock"))
        for action in (P.UPDATE, P.DELETE):
            self.assertFalse(self.thread.user_can(self.member, action))
            self.assertNotIn(
                action, BaseService.rights([self.thread], self.member)[self.thread.pk]
            )

    def test_it_stays_closed_when_the_matter_is_deleted(self):
        """The link to the corpus goes, and with it what closed the thread."""
        document = Document.objects.create(title="Memo", creator=self.owner)
        grant(self.member, document, [P.READ])
        about_it = Conversation.objects.create(
            title="About it",
            creator=self.member,
            chat_with_document=document,
            conversation_type="thread",
        )
        self.leave()
        grant(self.member, document, [])
        self.assertTrue(CorpusService.delete_corpus(self.owner, self.corpus).ok)
        document.delete()
        for thread in (self.thread, about_it):
            thread.refresh_from_db()
            self.assertIsNone(thread.chat_with_corpus or thread.chat_with_document)
            self.assertFalse(self.sees(thread))
            self.assertFalse(thread.can_moderate(self.member, "restore_thread"))
        self.assertFalse(self.sees(self.reply))
        self.assertTrue(self.sees(self.post))

    def test_a_thread_about_a_document_in_the_corpus(self):
        """They keep the document, but the thread was about the matter as well."""
        document, _, _ = self.corpus.add_document(
            document=Document.objects.create(title="Memo", creator=self.owner),
            user=self.owner,
        )
        grant(self.member, document, [P.READ])
        thread, other = (
            Conversation.objects.create(
                title="About it",
                creator=creator,
                chat_with_document=document,
                chat_with_corpus=self.corpus,
                conversation_type="thread",
            )
            for creator in (self.member, self.owner)
        )
        self.leave()
        self.assertTrue(CorpusService.delete_corpus(self.owner, self.corpus).ok)
        for _ in range(2):  # With the document, and when that is deleted as well.
            thread.refresh_from_db()
            other.refresh_from_db()
            self.assertFalse(self.sees(thread))
            self.assertFalse(thread.can_moderate(self.member, "lock"))
            self.assertTrue(self.sees(other, self.owner))
            Document.objects.filter(pk=document.pk).delete()

    def test_the_document_of_a_thread_goes_and_the_corpus_stays(self):
        """Then the thread is about the corpus, for them as for everyone else."""
        document = Document.objects.create(title="Memo", creator=self.owner)
        Conversation.objects.filter(pk=self.thread.pk).update(
            chat_with_document=document
        )
        self.thread.refresh_from_db()
        self.assertFalse(self.sees(self.thread))
        document.delete()
        self.thread.refresh_from_db()
        self.assertTrue(self.sees(self.thread))

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_wall_closes_it_only_as_long_as_it_stands(self):
        wall = barriers.screen("Acme", parties=[self.member], objects=[self.corpus])
        self.assertTrue(CorpusService.delete_corpus(self.owner, self.corpus).ok)
        self.thread.refresh_from_db()
        self.assertFalse(self.sees(self.thread))
        wall.delete()
        self.assertTrue(self.sees(self.thread))

    def test_a_member_keeps_it_when_the_corpus_is_deleted(self):
        self.assertTrue(CorpusService.delete_corpus(self.owner, self.corpus).ok)
        self.thread.refresh_from_db()
        self.assertTrue(self.sees(self.thread))
        self.assertTrue(self.thread.can_moderate(self.member, "lock"))

    def test_they_get_no_news_of_it(self):
        """The reason of a moderator can say what the matter is about."""
        for stays in (True, False):
            with self.subTest(stays=stays):
                Notification.objects.all().delete()
                if not stays:
                    self.leave()
                self.thread.lock(self.owner, "They settled at 3M")
                self.reply.conversation.refresh_from_db()
                self.post.soft_delete_message(self.owner, "They settled at 3M")
                self.thread.soft_delete_thread(self.owner, "They settled at 3M")
                told = Notification.objects.filter(recipient=self.member)
                self.assertEqual(told.count(), 3 if stays else 0)
                self.thread.restore_thread(self.owner)
                self.post.restore_message(self.owner)
                self.thread.unlock(self.owner)

    def test_a_group_can_open_it_to_them(self):
        """Only the grant that comes with starting a thread does not count."""
        group = Group.objects.create(name="Reviewers")
        group.user_set.add(self.member)
        self.leave()
        self.assertFalse(self.sees(self.thread))
        assign_perm("read_conversation", group, self.thread)
        self.assertTrue(self.sees(self.thread))

    def test_somebody_else_keeps_a_thread_that_was_shared_with_them(self):
        guest = User.objects.create_user(username="guest")
        grant(guest, self.thread, [P.READ])
        self.assertTrue(self.sees(self.thread, guest))

    def test_whoever_deleted_their_thread_can_bring_it_back(self):
        self.thread.soft_delete_thread(self.member)
        self.assertTrue(self.thread.can_moderate(self.member, "restore_thread"))
        self.leave()
        self.assertFalse(self.thread.can_moderate(self.member, "restore_thread"))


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

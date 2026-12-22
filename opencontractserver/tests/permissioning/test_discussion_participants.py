"""Who takes part in a chat or a thread, and who hears about it."""

from django.contrib.auth.models import AnonymousUser
from django.test import TestCase
from django.utils import timezone

from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.conversations.models import ChatMessage, Conversation
from opencontractserver.corpuses.models import Corpus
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

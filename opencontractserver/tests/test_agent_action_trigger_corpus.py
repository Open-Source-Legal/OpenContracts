"""Global agent actions run in the corpus that triggered them (#2610)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from django.contrib.auth import get_user_model
from django.test import TransactionTestCase

from opencontractserver.agents.models import AgentActionResult, AgentConfiguration
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
    MessageTypeChoices,
)
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
    CorpusActionExecution,
)
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.llms import agents
from opencontractserver.tasks.corpus_tasks import (
    process_corpus_action,
    process_message_corpus_action,
    process_thread_corpus_action,
)


class TestAgentActionTriggerCorpus(TransactionTestCase):
    """Dispatch, claim and execute for real; only the agent itself is faked."""

    def setUp(self):
        # Global actions only run while their installer is a site admin.
        self.user = get_user_model().objects.create_superuser(
            username="trigger-context", email="trigger@example.com", password="test"
        )
        self.home = Corpus.objects.create(title="Action home", creator=self.user)
        self.trigger = Corpus.objects.create(
            title="Triggering corpus", creator=self.user
        )
        self.action = CorpusAction.objects.create(
            name="Global action",
            corpus=self.home,
            creator=self.user,
            task_instructions="Summarize the input",
            run_on_all_corpuses=True,
            trigger="add_document",
        )
        self.agent = Mock()
        self.agent.config.model_name = "synthetic-model"
        self.agent.chat = AsyncMock(
            return_value=SimpleNamespace(content="Synthetic response", sources=[])
        )
        self.agent.get_conversation_id.return_value = None

    def test_document_action(self):
        document = Document.objects.create(title="Contract", creator=self.user)
        DocumentPath.objects.create(
            document=document,
            corpus=self.trigger,
            path="/contract.pdf",
            version_number=1,
            creator=self.user,
        )
        with self.fake_agent("for_document") as factory:
            process_corpus_action(
                self.trigger.pk, [document.pk], self.user.pk, "add_document"
            )
        result = self.assert_ran_in_triggering_corpus(factory)
        self.assertEqual(result.document_id, document.pk)

    def test_thread_action(self):
        thread, _ = self.create_thread("new_thread")
        with self.fake_agent("for_corpus") as factory:
            process_thread_corpus_action(self.trigger.pk, thread.pk, self.user.pk)
        result = self.assert_ran_in_triggering_corpus(factory)
        self.assertEqual(result.triggering_conversation_id, thread.pk)
        self.assertIsNone(result.triggering_message_id)

    def test_message_action(self):
        thread, message = self.create_thread("new_message")
        with self.fake_agent("for_corpus") as factory:
            process_message_corpus_action(
                self.trigger.pk, thread.pk, message.pk, self.user.pk
            )
        result = self.assert_ran_in_triggering_corpus(factory)
        self.assertEqual(result.triggering_conversation_id, thread.pk)
        self.assertEqual(result.triggering_message_id, message.pk)

    def fake_agent(self, factory_name):
        return patch.object(
            agents, factory_name, new_callable=AsyncMock, return_value=self.agent
        )

    def create_thread(self, trigger):
        self.action.trigger = trigger
        self.action.agent_config = AgentConfiguration.objects.create(
            name="Synthetic config", creator=self.user
        )
        self.action.save()
        thread = Conversation(
            title="Synthetic thread",
            conversation_type=ConversationTypeChoices.THREAD,
            chat_with_corpus=self.trigger,
            creator=self.user,
        )
        message = ChatMessage(
            conversation=thread,
            msg_type=MessageTypeChoices.HUMAN,
            content="Synthetic message",
            creator=self.user,
        )
        # Dispatch explicitly below instead of through the post-save signals.
        for row in (thread, message):
            setattr(row, "_skip_signals", True)
            row.save()
        return thread, message

    def assert_ran_in_triggering_corpus(self, factory):
        factory.assert_awaited_once()
        context = factory.call_args.kwargs
        self.assertEqual(context["corpus"].pk, self.trigger.pk)
        self.assertIn(self.trigger.title, context["system_prompt"])
        self.assertNotIn(self.home.title, context["system_prompt"])
        execution = CorpusActionExecution.objects.get(corpus_action=self.action)
        result = AgentActionResult.objects.get(corpus_action=self.action)
        self.assertEqual(execution.corpus_id, self.trigger.pk)
        self.assertEqual(execution.status, CorpusActionExecution.Status.COMPLETED)
        self.assertEqual(result.status, AgentActionResult.Status.COMPLETED)
        self.assertEqual(execution.agent_result_id, result.pk)
        return result

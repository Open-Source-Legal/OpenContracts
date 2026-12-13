"""Collection context survives real action dispatch, execution and persistence."""

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

from django.contrib.auth import get_user_model
from django.test import TransactionTestCase

from opencontractserver.agents.models import AgentActionResult
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
    CorpusActionContextError,
    CorpusActionExecution,
)
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.llms import agents
from opencontractserver.tasks.corpus_tasks import process_corpus_action


class TestAgentActionTriggerCorpus(TransactionTestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="trigger-context")
        self.home = Corpus.objects.create(
            title="Action home collection", creator=self.user
        )
        self.trigger = Corpus.objects.create(
            title="Trigger collection", creator=self.user
        )
        self.document = Document.objects.create(
            title="Synthetic contract", creator=self.user
        )
        DocumentPath.objects.create(
            document=self.document,
            corpus=self.trigger,
            path="contract.pdf",
            version_number=1,
            creator=self.user,
        )
        self.action = CorpusAction.objects.create(
            name="Global action",
            corpus=self.home,
            creator=self.user,
            task_instructions="Summarize the document",
            run_on_all_corpuses=True,
            trigger="add_document",
        )
        self.agent = Mock()
        self.agent.config.model_name = "synthetic-model"
        self.agent.chat = AsyncMock(
            return_value=SimpleNamespace(content="Synthetic response", sources=[])
        )
        self.agent.get_conversation_id.return_value = None

    def test_global_thread_dispatch_uses_trigger_collection(self):
        self.check_thread_dispatch("new_thread")

    def test_global_message_dispatch_uses_trigger_collection(self):
        self.check_thread_dispatch("new_message")

    def check_thread_dispatch(self, kind):
        from opencontractserver.agents.models import AgentConfiguration
        from opencontractserver.conversations.models import (
            ChatMessage,
            Conversation,
            ConversationTypeChoices,
            MessageTypeChoices,
        )
        from opencontractserver.tasks.corpus_tasks import (
            process_message_corpus_action,
            process_thread_corpus_action,
        )

        config = AgentConfiguration.objects.create(
            name="Synthetic config", creator=self.user
        )
        thread = Conversation(
            title="Synthetic thread",
            conversation_type=ConversationTypeChoices.THREAD,
            chat_with_corpus=self.trigger,
            creator=self.user,
        )
        thread._skip_signals = True
        thread.save()
        message = ChatMessage(
            conversation=thread,
            msg_type=MessageTypeChoices.HUMAN,
            content="Synthetic message",
            creator=self.user,
        )
        message._skip_signals = True
        message.save()
        self.action.trigger = kind
        self.action.agent_config = config
        self.action.save()
        with patch.object(
            agents, "for_corpus", new_callable=AsyncMock, return_value=self.agent
        ) as factory:
            if kind == "new_thread":
                process_thread_corpus_action(self.trigger.pk, thread.pk, self.user.pk)
            else:
                process_message_corpus_action(
                    self.trigger.pk, thread.pk, message.pk, self.user.pk
                )
        factory.assert_awaited_once()
        kwargs = factory.call_args.kwargs
        self.assertEqual(kwargs["corpus"].pk, self.trigger.pk)
        self.assertIn(self.trigger.title, kwargs["system_prompt"])
        self.assertNotIn(self.home.title, kwargs["system_prompt"])
        execution = CorpusActionExecution.objects.get(corpus_action=self.action)
        result = AgentActionResult.objects.get(corpus_action=self.action)
        self.assertEqual(execution.corpus_id, self.trigger.pk)
        self.assertEqual(execution.status, CorpusActionExecution.Status.COMPLETED)
        self.assertEqual(result.status, AgentActionResult.Status.COMPLETED)
        self.assertEqual(execution.agent_result_id, result.pk)
        self.assertEqual(result.triggering_conversation_id, thread.pk)
        self.assertEqual(
            result.triggering_message_id, message.pk if kind == "new_message" else None
        )

    def test_legacy_positional_document_call_uses_home_collection(self):
        from opencontractserver.tasks.agent_tasks import run_agent_corpus_action

        with patch.object(
            agents, "for_document", new_callable=AsyncMock, return_value=self.agent
        ) as factory:
            outcome = run_agent_corpus_action.apply(
                args=[self.action.pk, self.document.pk, self.user.pk, None, False],
                throw=True,
            )
        self.assertEqual(outcome.result["status"], "completed")
        self.assert_document_context(factory, self.home)

    def test_same_collection_dispatch_uses_home_collection(self):
        self.action.corpus = self.trigger
        self.action.run_on_all_corpuses = False
        self.action.save()
        with patch.object(
            agents, "for_document", new_callable=AsyncMock, return_value=self.agent
        ) as factory:
            process_corpus_action(
                self.trigger.pk, [self.document.pk], self.user.pk, "add_document"
            )
        self.assert_document_context(factory, self.trigger)
        self.assertEqual(
            CorpusActionExecution.objects.get(corpus_action=self.action).corpus_id,
            self.trigger.pk,
        )

    def test_legacy_bulk_queue_uses_home_collection(self):
        executions = CorpusActionExecution.bulk_queue(
            self.action, [self.document.pk], "manual_batch", self.user.pk
        )
        self.assertEqual(executions[0].corpus_id, self.home.pk)

    def test_missing_explicit_collection_does_not_fall_back(self):
        missing_id = self.trigger.pk
        self.trigger.delete()
        self.assert_document_rejected(missing_id, CorpusActionContextError)

    def test_numeric_string_explicit_collection_uses_trigger_collection(self):
        from opencontractserver.tasks.agent_tasks import run_agent_corpus_action

        with patch.object(
            agents, "for_document", new_callable=AsyncMock, return_value=self.agent
        ) as factory:
            outcome = run_agent_corpus_action.apply(
                args=[self.action.pk, self.document.pk, self.user.pk],
                kwargs={"corpus_id": str(self.trigger.pk)},
                throw=True,
            )
        self.assertEqual(outcome.result["status"], "completed")
        self.assert_document_context(factory, self.trigger)

    def test_malformed_context_preserves_lookup_exception_cause(self):
        for corpus_id, error in [("not-an-id", ValueError), ({"id": 1}, TypeError)]:
            with self.subTest(corpus_id=corpus_id):
                with self.assertRaises(CorpusActionContextError) as raised:
                    self.action.get_execution_corpus(cast(Any, corpus_id))
                self.assertIsInstance(raised.exception.__cause__, error)

    def test_non_global_action_rejects_other_collection(self):
        self.action.run_on_all_corpuses = False
        self.action.save()
        self.assert_document_rejected(self.trigger.pk, ValueError)

    def test_document_outside_explicit_collection_is_rejected(self):
        self.assert_document_rejected(self.home.pk, ValueError)

    def assert_document_rejected(self, corpus_id, error):
        import asyncio

        from opencontractserver.tasks.agent_tasks import _run_agent_corpus_action_async

        with patch.object(agents, "for_document", new_callable=AsyncMock) as factory:
            with self.assertRaises(error):
                asyncio.run(
                    _run_agent_corpus_action_async(
                        self.action.pk,
                        self.document.pk,
                        self.user.pk,
                        corpus_id=corpus_id,
                    )
                )
        factory.assert_not_awaited()
        self.assertFalse(
            AgentActionResult.objects.filter(corpus_action=self.action).exists()
        )

    def test_rejected_wrapper_preserves_completed_result(self):
        self.check_rejected_wrapper_result(AgentActionResult.Status.COMPLETED)

    def test_rejected_wrapper_preserves_running_result(self):
        self.check_rejected_wrapper_result(AgentActionResult.Status.RUNNING)

    def test_rejected_wrapper_does_not_create_result(self):
        self.check_rejected_wrapper_result(None)

    def check_rejected_wrapper_result(self, status):
        from celery.exceptions import Retry
        from django.utils import timezone

        from opencontractserver.tasks.agent_tasks import run_agent_corpus_action

        if status is not None:
            AgentActionResult.objects.create(
                corpus_action=self.action,
                document=self.document,
                creator=self.user,
                status=status,
                agent_response="Existing response",
                error_message="Existing marker",
                execution_metadata={"synthetic": "preserve"},
                started_at=timezone.now(),
                completed_at=(
                    timezone.now()
                    if status == AgentActionResult.Status.COMPLETED
                    else None
                ),
            )
        results = AgentActionResult.objects.filter(corpus_action=self.action)
        before = list(results.values())
        missing = Corpus.objects.create(title="Missing", creator=self.user)
        missing_id = missing.pk
        missing.delete()
        for reason, corpus_id, global_action in [
            ("missing corpus", missing_id, True),
            ("inapplicable action", self.trigger.pk, False),
            ("outside corpus", self.home.pk, True),
            ("malformed string", "not-an-id", True),
            ("malformed mapping", {"id": self.trigger.pk}, True),
        ]:
            with self.subTest(reason=reason):
                self.action.run_on_all_corpuses = global_action
                self.action.save()
                execution = CorpusActionExecution.bulk_queue(
                    self.action, [self.document.pk], "add_document", self.user.pk
                )[0]
                with patch.object(
                    agents, "for_document", new_callable=AsyncMock
                ) as factory:
                    with self.assertRaises(Retry):
                        run_agent_corpus_action.apply(
                            args=[
                                self.action.pk,
                                self.document.pk,
                                self.user.pk,
                                execution.pk,
                                False,
                                corpus_id,
                            ],
                            throw=True,
                        )
                factory.assert_not_awaited()
                execution.refresh_from_db()
                self.assertEqual(execution.status, CorpusActionExecution.Status.FAILED)
                self.assertTrue(execution.error_message)
                self.assertIsNotNone(execution.completed_at)
                self.assertIsNone(execution.agent_result_id)
                self.assertEqual(list(results.values()), before)

    def test_agent_failure_marks_execution_failed_and_allows_retry(self):
        self.check_agent_failure_and_retry(RuntimeError("Synthetic agent failure"))

    def test_agent_value_error_marks_owned_result_failed_and_allows_retry(self):
        self.check_agent_failure_and_retry(ValueError("Synthetic agent failure"))

    def test_agent_type_error_marks_owned_result_failed_and_allows_retry(self):
        self.check_agent_failure_and_retry(TypeError("Synthetic agent failure"))

    def test_agent_lookup_error_marks_owned_result_failed_and_allows_retry(self):
        self.check_agent_failure_and_retry(
            Corpus.DoesNotExist("Synthetic agent failure")
        )

    def check_agent_failure_and_retry(self, error):
        from celery.exceptions import Retry

        from opencontractserver.tasks.agent_tasks import run_agent_corpus_action

        self.agent.chat.side_effect = error
        with patch.object(
            agents, "for_document", new_callable=AsyncMock, return_value=self.agent
        ):
            with self.assertRaises(Retry):
                process_corpus_action(
                    self.trigger.pk, [self.document.pk], self.user.pk, "add_document"
                )
        execution = CorpusActionExecution.objects.get(corpus_action=self.action)
        result = AgentActionResult.objects.get(corpus_action=self.action)
        self.assertEqual(execution.corpus_id, self.trigger.pk)
        self.assertEqual(execution.status, CorpusActionExecution.Status.FAILED)
        self.assertEqual(result.status, AgentActionResult.Status.FAILED)
        self.assertIn("Synthetic agent failure", execution.error_message)
        self.agent.chat.side_effect = None
        with patch.object(
            agents, "for_document", new_callable=AsyncMock, return_value=self.agent
        ):
            run_agent_corpus_action.apply(
                args=[
                    self.action.pk,
                    self.document.pk,
                    self.user.pk,
                    execution.pk,
                    False,
                    self.trigger.pk,
                ],
                throw=True,
            )
        execution.refresh_from_db()
        result.refresh_from_db()
        self.assertEqual(execution.status, CorpusActionExecution.Status.COMPLETED)
        self.assertEqual(result.status, AgentActionResult.Status.COMPLETED)
        self.assertEqual(
            AgentActionResult.objects.filter(corpus_action=self.action).count(), 1
        )

    def test_thread_rejects_contradictory_explicit_collection(self):
        import asyncio

        from opencontractserver.conversations.models import (
            Conversation,
            ConversationTypeChoices,
        )
        from opencontractserver.tasks.agent_tasks import _run_agent_thread_action_async

        thread = Conversation(
            title="Synthetic thread",
            conversation_type=ConversationTypeChoices.THREAD,
            chat_with_corpus=self.trigger,
            creator=self.user,
        )
        thread._skip_signals = True
        thread.save()
        with patch.object(agents, "for_corpus", new_callable=AsyncMock) as factory:
            with self.assertRaisesMessage(ValueError, "Thread does not belong"):
                asyncio.run(
                    _run_agent_thread_action_async(
                        self.action.pk, thread.pk, None, self.user.pk, self.home.pk
                    )
                )
        factory.assert_not_awaited()
        self.assertFalse(
            AgentActionResult.objects.filter(corpus_action=self.action).exists()
        )

    def test_legacy_positional_thread_call_uses_home_collection(self):
        from opencontractserver.conversations.models import (
            Conversation,
            ConversationTypeChoices,
        )
        from opencontractserver.tasks.agent_tasks import run_agent_thread_action

        thread = Conversation(
            title="Synthetic thread",
            conversation_type=ConversationTypeChoices.THREAD,
            chat_with_corpus=self.home,
            creator=self.user,
        )
        thread._skip_signals = True
        thread.save()
        with patch.object(
            agents, "for_corpus", new_callable=AsyncMock, return_value=self.agent
        ) as factory:
            outcome = run_agent_thread_action.apply(
                args=[self.action.pk, thread.pk, None, self.user.pk, None], throw=True
            )
        self.assertEqual(outcome.result["status"], "completed")
        self.assertEqual(factory.call_args.kwargs["corpus"].pk, self.home.pk)
        self.assertEqual(
            AgentActionResult.objects.get(corpus_action=self.action).status,
            AgentActionResult.Status.COMPLETED,
        )

    def assert_document_context(self, factory, corpus):
        factory.assert_awaited_once()
        kwargs = factory.call_args.kwargs
        self.assertEqual(kwargs["corpus"].pk, corpus.pk)
        self.assertIn(corpus.title, kwargs["system_prompt"])
        result = AgentActionResult.objects.get(
            corpus_action=self.action, document=self.document
        )
        self.assertEqual(result.status, AgentActionResult.Status.COMPLETED)
        return result

    def test_global_document_dispatch_uses_trigger_collection(self):
        with patch.object(
            agents, "for_document", new_callable=AsyncMock, return_value=self.agent
        ) as factory:
            process_corpus_action(
                self.trigger.pk, [self.document.pk], self.user.pk, "add_document"
            )
        result = self.assert_document_context(factory, self.trigger)
        self.assertNotIn(self.home.title, factory.call_args.kwargs["system_prompt"])
        execution = CorpusActionExecution.objects.get(
            corpus_action=self.action, document=self.document
        )
        self.assertEqual(execution.corpus_id, self.trigger.pk)
        self.assertEqual(execution.status, CorpusActionExecution.Status.COMPLETED)
        self.assertEqual(execution.agent_result_id, result.pk)

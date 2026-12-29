"""Authorization of corpus actions at configuration, dispatch and execution."""

from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase, override_settings
from walls import barriers

from config.graphql.schema import schema
from opencontractserver.agents.models import AgentConfiguration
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
from opencontractserver.corpuses.services.corpus_actions import CorpusActionService
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.tasks.agent_tasks import (
    run_agent_corpus_action,
    run_agent_thread_action,
)
from opencontractserver.tasks.corpus_tasks import (
    process_corpus_action,
    process_message_corpus_action,
)
from opencontractserver.tests.helpers import execute_as
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)

AGENT_TASKS = "opencontractserver.tasks.agent_tasks."


class CorpusActionScopeTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="owner")
        self.editor = User.objects.create_user(username="editor")
        self.corpus = Corpus.objects.create(title="Corpus", creator=self.owner)
        grant(self.editor, self.corpus, [P.READ, P.UPDATE])
        self.action = CorpusAction.objects.create(
            name="Review",
            corpus=self.corpus,
            creator=self.owner,
            trigger="add_document",
            task_instructions="Review",
        )
        self.action_id = to_global_id("CorpusActionType", self.action.pk)

    def execute(self, user, mutation, **variables):
        response = schema.execute_sync(
            mutation,
            variable_values=variables,
            context_value=SimpleNamespace(user=user),
        )
        self.assertIsNone(response.errors)
        assert response.data is not None
        return next(iter(response.data.values()))["ok"]

    def document(self, user):
        doc = Document.objects.create(title=user.username, creator=user)
        DocumentPath.objects.create(
            creator=user,
            corpus=self.corpus,
            document=doc,
            version_number=1,
            path=f"/{doc.title}",
        )
        return doc

    def test_global_setting_requires_admin_on_create_and_update(self):
        create = """mutation($c:ID!, $allCorpora:Boolean!) {
            createCorpusAction(corpusId:$c, trigger:"add_document",
                taskInstructions:"Read", runOnAllCorpuses:$allCorpora) { ok }
        }"""
        corpus_id = to_global_id("CorpusType", self.corpus.pk)
        self.assertFalse(self.execute(self.owner, create, c=corpus_id, allCorpora=True))
        self.assertFalse(
            self.execute(
                self.owner,
                """mutation($id:ID!) {
            updateCorpusAction(id:$id, runOnAllCorpuses:true) { ok }
        }""",
                id=self.action_id,
            )
        )
        self.assertFalse(CorpusAction.objects.filter(run_on_all_corpuses=True).exists())
        self.assertTrue(self.execute(self.owner, create, c=corpus_id, allCorpora=False))

    def test_readable_agent_bound_to_another_corpus_is_rejected(self):
        other = Corpus.objects.create(title="Other", creator=self.owner)
        agent = AgentConfiguration.objects.create(
            name="Local agent",
            creator=self.owner,
            scope="CORPUS",
            corpus=other,
            system_instructions="Review",
            is_active=True,
        )
        agent_id = to_global_id("AgentConfigurationType", agent.pk)
        self.assertTrue(agent.user_can(self.owner, P.READ))
        self.assertFalse(
            self.execute(
                self.owner,
                """mutation($c:ID!, $a:ID!) {
            createCorpusAction(corpusId:$c, trigger:"add_document",
                taskInstructions:"Read", agentConfigId:$a) { ok }
        }""",
                c=to_global_id("CorpusType", self.corpus.pk),
                a=agent_id,
            )
        )
        self.assertFalse(
            self.execute(
                self.owner,
                """mutation($id:ID!, $a:ID!) {
            updateCorpusAction(id:$id, agentConfigId:$a) { ok }
        }""",
                id=self.action_id,
                a=agent_id,
            )
        )
        self.assertFalse(CorpusAction.objects.filter(agent_config=agent).exists())

    def test_installer_losing_update_stops_changes_and_dispatch(self):
        self.action.creator = self.editor
        self.action.save()
        grant(self.editor, self.action, [P.CRUD])
        grant(self.editor, self.corpus, [P.READ])
        self.assertFalse(
            self.execute(
                self.editor,
                """mutation($id:ID!) {
            updateCorpusAction(id:$id, name:"Changed") { ok }
        }""",
                id=self.action_id,
            )
        )
        self.assertFalse(
            self.execute(
                self.editor,
                """mutation($id:String!) {
            deleteCorpusAction(id:$id) { ok }
        }""",
                id=self.action_id,
            )
        )
        self.action.refresh_from_db()
        self.assertEqual(self.action.name, "Review")
        doc = self.document(self.owner)
        with patch(AGENT_TASKS + "run_agent_corpus_action.delay") as delay:
            process_corpus_action.run(self.corpus.pk, [doc.pk], self.owner.pk)
            delay.assert_not_called()

    def delete_as(self, user) -> bool:
        return self.execute(
            user,
            "mutation($id:String!) { deleteCorpusAction(id:$id) { ok } }",
            id=self.action_id,
        )

    def listed_for(self, user) -> bool:
        data = execute_as(
            user,
            "query($c:ID!) { corpusActions(corpusId:$c) { edges { node { id } } } }",
            c=to_global_id("CorpusType", self.corpus.pk),
        )
        return {"node": {"id": self.action_id}} in data["corpusActions"]["edges"]

    def test_whoever_edits_the_corpus_sees_and_deletes_its_actions(self):
        reader = User.objects.create_user(username="reader")
        grant(reader, self.corpus, [P.READ])
        outsider = User.objects.create_user(username="outsider")
        for user, allowed in ((reader, False), (outsider, False), (self.editor, True)):
            with self.subTest(user=user.username):
                self.assertEqual(self.listed_for(user), allowed)
                self.assertEqual(self.delete_as(user), allowed)
                self.assertNotEqual(
                    CorpusAction.objects.filter(pk=self.action.pk).exists(), allowed
                )

    def test_deleting_is_all_that_editing_the_corpus_adds(self):
        document = self.document(self.editor)
        self.assertTrue(self.action.user_can(self.editor, P.DELETE))
        for right in (P.UPDATE, P.CRUD, P.PERMISSION, P.PUBLISH):
            with self.subTest(right=right):
                self.assertFalse(self.action.user_can(self.editor, right))
        self.assertFalse(
            self.execute(
                self.editor,
                'mutation($id:ID!) { updateCorpusAction(id:$id, name:"Mine") { ok } }',
                id=self.action_id,
            )
        )
        run = CorpusActionService.batch_run_on_corpus(self.editor, self.action.pk)
        self.assertFalse(run.ok)
        self.assertFalse(CorpusActionExecution.objects.filter(document=document))

    def test_what_an_action_is_told_takes_read_on_the_action(self):
        CorpusAction.objects.filter(pk=self.action.pk).update(
            pre_authorized_tools=["update_document_summary"]
        )
        colleague = User.objects.create_user(username="colleague")
        grant(colleague, self.corpus, [P.READ])
        grant(colleague, self.action, [P.READ])
        told = {
            "taskInstructions": "Review",
            "preAuthorizedTools": ["update_document_summary"],
        }
        for user, expected in (
            (self.owner, told),
            (colleague, told),
            (self.editor, {"taskInstructions": "", "preAuthorizedTools": []}),
        ):
            with self.subTest(user=user.username):
                data = execute_as(
                    user,
                    """{ corpusActions { edges { node {
                        name taskInstructions preAuthorizedTools
                    } } } }""",
                )
                (edge,) = data["corpusActions"]["edges"]
                self.assertEqual(edge["node"], {"name": "Review", **expected})

    def test_an_action_for_all_corpuses_takes_a_superuser(self):
        CorpusAction.objects.filter(pk=self.action.pk).update(run_on_all_corpuses=True)
        self.assertFalse(self.listed_for(self.editor))
        self.assertFalse(self.delete_as(self.editor))
        self.assertFalse(self.delete_as(self.owner))
        admin = User.objects.create_superuser(username="site-admin", password="x")
        self.assertFalse(self.delete_as(admin))
        grant(admin, self.corpus, [P.READ, P.UPDATE])
        self.assertTrue(self.delete_as(admin))

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_wall_around_the_corpus_keeps_an_editor_from_its_actions(self):
        barriers.screen("Conflict", parties=[self.editor], objects=[self.corpus])
        self.assertFalse(self.action.user_can(self.editor, P.READ))
        self.assertFalse(self.delete_as(self.editor))
        self.assertTrue(self.delete_as(self.owner))

    def test_batch_checks_action_and_filters_counts_then_rechecks_live_path(self):
        doc = self.document(self.editor)
        self.document(self.owner)
        run = CorpusActionService.batch_run_on_corpus
        self.assertFalse(run(self.editor, self.action.pk).ok)
        self.assertFalse(CorpusActionExecution.objects.exists())
        grant(self.editor, self.action, [P.READ])
        with patch(
            AGENT_TASKS + "run_agent_corpus_action.delay"
        ) as delay, self.captureOnCommitCallbacks(execute=True):
            result = run(self.editor, self.action.pk)
        self.assertTrue(result.ok, result.error)
        assert result.value is not None
        self.assertEqual(result.value.total_active_documents, 1)
        execution = CorpusActionExecution.objects.get()
        self.assertEqual(execution.document_id, doc.pk)
        DocumentPath.objects.filter(document=doc).update(is_deleted=True)
        with patch(AGENT_TASKS + "_run_agent_corpus_action_async") as worker:
            run_agent_corpus_action.run(**delay.call_args.kwargs)
            worker.assert_not_called()
        execution.refresh_from_db()
        self.assertEqual(execution.status, CorpusActionExecution.Status.SKIPPED)

    def test_delivery_does_not_reopen_an_execution_after_access_returns(self):
        doc = self.document(self.owner)
        with patch(AGENT_TASKS + "run_agent_corpus_action.delay") as delay:
            process_corpus_action.run(self.corpus.pk, [doc.pk], self.owner.pk)
        job = delay.call_args.kwargs
        execution = CorpusActionExecution.objects.get()
        paths = DocumentPath.objects.filter(document=doc, corpus=self.corpus)
        paths.update(is_deleted=True)
        with patch(
            AGENT_TASKS + "_run_agent_corpus_action_async", return_value={}
        ) as worker:
            run_agent_corpus_action.run(**job)
            execution.refresh_from_db()
            self.assertEqual(execution.status, CorpusActionExecution.Status.SKIPPED)
            paths.update(is_deleted=False)
            run_agent_corpus_action.run(**job)
            worker.assert_not_called()
        execution.refresh_from_db()
        self.assertEqual(execution.status, CorpusActionExecution.Status.SKIPPED)

    def test_failed_execution_can_retry_once_and_completed_delivery_is_ignored(self):
        doc = self.document(self.owner)
        with patch(AGENT_TASKS + "run_agent_corpus_action.delay") as delay:
            process_corpus_action.run(self.corpus.pk, [doc.pk], self.owner.pk)
        job = delay.call_args.kwargs
        execution = CorpusActionExecution.objects.get()
        execution.mark_failed("Temporary failure")
        with patch(
            AGENT_TASKS + "_run_agent_corpus_action_async", return_value={}
        ) as worker:
            run_agent_corpus_action.run(**job)
            run_agent_corpus_action.run(**job)
            worker.assert_called_once()
        execution.refresh_from_db()
        self.assertEqual(execution.status, CorpusActionExecution.Status.COMPLETED)

    def test_global_action_tracks_target_and_stops_after_demotion(self):
        self.owner.is_superuser = True
        self.owner.save()
        self.action.run_on_all_corpuses = True
        self.action.save()
        self.corpus = Corpus.objects.create(title="Target", creator=self.editor)
        doc = self.document(self.editor)
        args = self.corpus.pk, [doc.pk], self.editor.pk
        with patch(AGENT_TASKS + "run_agent_corpus_action.delay") as delay:
            process_corpus_action.run(*args)
            execution = CorpusActionExecution.objects.get()
            self.assertEqual(execution.corpus_id, self.corpus.pk)
            self.owner.is_superuser = False
            self.owner.save()
            process_corpus_action.run(*args)
            delay.assert_called_once()
        with patch(AGENT_TASKS + "_run_agent_corpus_action_async") as worker:
            run_agent_corpus_action.run(**delay.call_args.kwargs)
            worker.assert_not_called()
        execution.refresh_from_db()
        self.assertEqual(execution.status, CorpusActionExecution.Status.SKIPPED)

    def test_message_and_execution_must_match_the_thread(self):
        self.action.trigger = "new_message"
        self.action.agent_config = AgentConfiguration.objects.create(
            name="Message moderator", creator=self.owner
        )
        self.action.save()

        def thread():
            row = Conversation(
                title="Discussion",
                creator=self.owner,
                conversation_type=ConversationTypeChoices.THREAD,
                chat_with_corpus=self.corpus,
            )
            row._skip_signals = True
            row.save()
            return row

        first, second = thread(), thread()
        message = ChatMessage(
            conversation=first,
            creator=self.owner,
            msg_type=MessageTypeChoices.HUMAN,
            content="Reply",
        )
        message._skip_signals = True
        message.save()
        with patch(AGENT_TASKS + "run_agent_thread_action.delay") as delay:
            process_message_corpus_action.run(
                self.corpus.pk, second.pk, message.pk, self.owner.pk
            )
            delay.assert_not_called()
            self.assertFalse(CorpusActionExecution.objects.exists())
            process_message_corpus_action.run(
                self.corpus.pk, first.pk, message.pk, self.owner.pk
            )
            delay.assert_called_once()
        with patch(AGENT_TASKS + "_run_agent_thread_action_async") as worker:
            run_agent_thread_action.run(
                **{**delay.call_args.kwargs, "conversation_id": second.pk}
            )
            worker.assert_not_called()
        self.assertEqual(
            CorpusActionExecution.objects.get().status,
            CorpusActionExecution.Status.QUEUED,
        )

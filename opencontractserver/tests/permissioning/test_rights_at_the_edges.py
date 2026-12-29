"""Places next to the access rules that have to follow them.

An import, the report of an analyzer, the memory of an agent and the log of a run each
pass on what a rule decided earlier, or for somebody else.
"""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync
from django.contrib.auth.models import AnonymousUser
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from pydantic_ai.models.test import TestModel
from rest_framework.test import APIRequestFactory
from walls import barriers

from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.analyzer.services import AnalysisLifecycleService
from opencontractserver.analyzer.views import AnalysisCallbackView
from opencontractserver.annotations.models import Annotation
from opencontractserver.conversations.models import ChatMessage, Conversation
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
    CorpusActionExecution,
    CorpusActionTrigger,
)
from opencontractserver.corpuses.services import CorpusDocumentService, CorpusService
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.extracts.models import Column, Fieldset
from opencontractserver.llms import agents
from opencontractserver.llms.agents.core_agents import AgentConfig, CorpusAgentContext
from opencontractserver.llms.agents.pydantic_ai_agents import _get_function_tools
from opencontractserver.llms.tools.core_tools.extracts_and_analyzers import (
    start_analysis,
)
from opencontractserver.notifications.models import Notification
from opencontractserver.shared.services.base import BaseService
from opencontractserver.tasks.analyzer_tasks import import_analysis
from opencontractserver.tasks.corpus_tasks import process_corpus_action
from opencontractserver.tasks.doc_tasks import _processing_refusal
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.permissioning.test_run_results import RunCase
from opencontractserver.types.enums import JobStatus
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.export_v2 import package_action_trail
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.import_v2 import import_conversations
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)

enforced = override_settings(WALLS_ENFORCE_WALLS=True)


class ImportedConversationTests(RunCase):
    """A public conversation can be read without access to its corpus."""

    def imported(self, user, **thread) -> Conversation:
        threads = [{"id": "c", "title": "Terms", "is_public": True, **thread}]
        messages = [{"id": "m", "conversation_id": "c", "content": "hello"}]
        import_conversations(threads, messages, [], self.corpus, user)
        return Conversation.objects.get(title="Terms")

    def test_an_editor_does_not_publish_a_thread(self):
        grant(self.reader, self.corpus, [P.READ, P.CREATE, P.UPDATE])
        thread = self.imported(self.reader, conversation_type="thread")
        reply = ChatMessage.objects.create(
            conversation=thread, creator=self.owner, msg_type="HUMAN", content="Secret"
        )
        self.assertFalse(thread.is_public)
        for user in (AnonymousUser(), User.objects.create_user("outsider")):
            self.assertFalse(BaseService.is_readable(Conversation, thread.pk, user))
            self.assertFalse(BaseService.is_readable(ChatMessage, reply.pk, user))
        self.assertTrue(BaseService.is_readable(ChatMessage, reply.pk, self.reader))

    def test_nor_one_that_stays_public_when_the_corpus_is_closed(self):
        Corpus.objects.filter(pk=self.corpus.pk).update(is_public=True)
        self.corpus.refresh_from_db()
        grant(self.reader, self.corpus, [P.READ, P.CREATE, P.UPDATE])
        thread = self.imported(self.reader, conversation_type="thread")
        self.assertTrue(BaseService.is_readable(Conversation, thread.pk, None))
        self.corpus.is_public = False
        self.corpus.save()
        self.assertFalse(BaseService.is_readable(Conversation, thread.pk, None))

    def test_whoever_may_publish_keeps_the_flag(self):
        self.assertTrue(self.imported(self.owner).is_public)


class ReportedResultTests(RunCase):
    """An external analyzer can take long, and rights can go meanwhile."""

    def setUp(self):
        super().setUp()
        self.editor = User.objects.create_user("editor")
        grant(self.editor, self.corpus, [P.READ, P.UPDATE])
        self.analysis = Analysis.objects.create(
            analyzer=self.analyzer, analyzed_corpus=self.corpus, creator=self.editor
        )
        self.analysis.analyzed_documents.add(self.document)

    def results(self, *documents) -> Any:
        label = {
            "id": "1",
            "text": "Lease",
            "color": "#fff",
            "description": "",
            "icon": "tag",
            "label_type": "DOC_TYPE_LABEL",
        }
        return {
            "doc_labels": {"1": label},
            "text_labels": {},
            "label_set": {
                "id": "1",
                "title": "Labels",
                "description": "",
                "icon_data": None,
                "icon_name": "",
                "creator": "x",
            },
            "annotated_docs": {
                str(document.pk): {"doc_labels": ["1"], "labelled_text": []}
                for document in documents or [self.document]
            },
        }

    def report(self, *documents) -> int:
        """How many annotations the results leave."""
        import_analysis(self.editor.pk, self.analysis.pk, self.results(*documents))
        self.analysis.refresh_from_db()
        return Annotation.objects.filter(analysis=self.analysis).count()

    def assert_refused(self):
        self.assertEqual(self.report(), 0)
        self.assertEqual(self.analysis.status, JobStatus.FAILED)
        self.assertTrue(self.analysis.error_message)

    def test_results_of_an_allowed_run_are_stored(self):
        self.assertEqual(self.report(), 1)
        self.assertNotEqual(self.analysis.status, JobStatus.FAILED)

    def test_whoever_lost_the_right_to_change_the_corpus(self):
        grant(self.editor, self.corpus, [P.READ])
        self.assert_refused()

    def test_whoever_lost_the_corpus(self):
        grant(self.editor, self.corpus, [])
        self.assert_refused()

    def test_what_does_not_concern_a_run_that_is_over(self):
        """Switching something off stops the next run, and a new version of the document
        does not make the results wrong."""
        action = CorpusAction.objects.create(
            name="Label",
            corpus=self.corpus,
            analyzer=self.analyzer,
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
            creator=self.owner,
            disabled=True,
        )
        Analyzer.objects.filter(pk=self.analyzer.pk).update(disabled=True)
        DocumentPath.objects.filter(document=self.document).update(is_current=False)
        grant(self.editor, self.document, [P.READ])
        self.assertEqual(self.report(), 1)
        Annotation.objects.all().delete()
        grant(self.editor, self.corpus, [P.READ])  # The action does not rest on them.
        Analysis.objects.filter(pk=self.analysis.pk).update(corpus_action=action)
        self.assertEqual(self.report(), 1)

    @enforced
    def test_an_action_for_all_corpuses_stops_at_a_hold_on_one_of_them(self):
        admin = User.objects.create_superuser("installer", password="x")
        action = CorpusAction.objects.create(
            name="Label everything",
            corpus=Corpus.objects.create(title="Templates", creator=admin),
            analyzer=self.analyzer,
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
            creator=admin,
            run_on_all_corpuses=True,
        )
        Analysis.objects.filter(pk=self.analysis.pk).update(corpus_action=action)
        self.analysis.refresh_from_db()
        self.assertTrue(AnalysisLifecycleService.still_allowed(self.analysis))
        self.assertEqual(self.report(), 1)
        Annotation.objects.all().delete()
        barriers.hold(
            "Litigation",
            objects=[self.corpus],
            permissions=["corpuses.update_corpus"],
        )
        self.assertFalse(AnalysisLifecycleService.still_allowed(self.analysis))
        self.assert_refused()

    def post(self, token) -> int:
        request = APIRequestFactory().post(
            "/", self.results(), format="json", HTTP_CALLBACK_TOKEN=token
        )
        view = AnalysisCallbackView.as_view()
        with self.captureOnCommitCallbacks(execute=True):
            response = view(request, analysis_id=self.analysis.pk)
        self.analysis.refresh_from_db()
        return response.status_code

    def notices(self) -> list[Any]:
        rows = Notification.objects.filter(
            recipient=self.editor, data__analysis_id=self.analysis.pk
        )
        return list(rows.order_by("pk").values_list("data__status", flat=True))

    def assert_reported_again(self, token):
        """Nothing is lost if the rights come back."""
        self.assertEqual(self.post(token), 200)
        self.assertEqual(self.analysis.status, JobStatus.COMPLETED)
        self.assertFalse(self.analysis.error_message)
        self.assertEqual(self.notices(), ["failed", "completed"])
        self.assertEqual(Annotation.objects.filter(analysis=self.analysis).count(), 1)
        self.assertEqual(self.post(token), 403)  # The token is used up now.

    def test_the_analyzer_and_the_owner_are_told(self):
        token = self.analysis.rotate_callback_token()
        grant(self.editor, self.corpus, [P.READ])
        self.assertEqual(self.post(token), 403)
        self.assertEqual(self.analysis.status, JobStatus.FAILED)
        self.assertEqual(self.notices(), ["failed"])
        grant(self.editor, self.corpus, [P.READ, P.UPDATE])
        self.assert_reported_again(token)

    @enforced
    def test_a_run_whose_documents_were_all_closed_for_a_while(self):
        token = self.analysis.rotate_callback_token()
        wall = barriers.screen(
            "Conflict", parties=[self.editor], objects=[self.document]
        )
        self.assertEqual(self.post(token), 403)
        wall.delete()
        self.assert_reported_again(token)

    def test_results_that_waited_too_long(self):
        """The view let them in, and the rights went while they were in the queue."""
        token = self.analysis.rotate_callback_token()
        token_hash = self.analysis.callback_token_hash
        self.assertTrue(self.analysis.redeem_callback_token(token))
        grant(self.editor, self.corpus, [P.READ])
        import_analysis(
            self.editor.pk,
            self.analysis.pk,
            self.results(),
            callback_token_hash=token_hash,
        )
        self.assertEqual(self.notices(), ["failed"])
        grant(self.editor, self.corpus, [P.READ, P.UPDATE])
        self.assert_reported_again(token)

    def test_the_log_of_the_action_says_how_it_ended(self):
        action = CorpusAction.objects.create(
            name="Label",
            corpus=self.corpus,
            analyzer=self.analyzer,
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
            creator=self.owner,
        )
        status = CorpusActionExecution.Status
        other = Document.objects.create(title="Skipped", creator=self.owner)

        def execution(document, state):
            return CorpusActionExecution.objects.create(
                corpus_action=action,
                corpus=self.corpus,
                document=document,
                analysis=self.analysis,
                creator=self.editor,
                action_type=CorpusActionExecution.ActionType.ANALYZER,
                trigger=action.trigger,
                queued_at=timezone.now(),
                status=state,
            )

        run = execution(self.document, status.RUNNING)
        skipped = execution(other, status.SKIPPED)
        grant(self.editor, self.corpus, [P.READ])
        self.assert_refused()
        run.refresh_from_db()
        self.assertEqual(run.status, status.FAILED)
        self.assertIn("may not run it any more", run.error_message)

        grant(self.editor, self.corpus, [P.READ, P.UPDATE])
        self.assertEqual(self.report(), 1)
        run.refresh_from_db()
        self.assertEqual(run.status, status.COMPLETED)
        self.assertEqual(run.error_message, "")
        skipped.refresh_from_db()
        self.assertEqual(skipped.status, status.SKIPPED)

        CorpusActionExecution.objects.filter(pk=run.pk).update(status=status.RUNNING)
        with patch(
            "opencontractserver.tasks.analyzer_tasks.import_annotations_from_analysis",
            return_value=False,
        ):
            self.report()
        run.refresh_from_db()
        self.assertEqual(run.status, status.FAILED)

    def test_a_deactivated_account(self):
        User.objects.filter(pk=self.editor.pk).update(is_active=False)
        self.assert_refused()

    @enforced
    def test_a_corpus_on_hold(self):
        barriers.hold(
            "Litigation",
            objects=[self.corpus],
            permissions=["corpuses.update_corpus"],
        )
        self.assert_refused()

    @enforced
    def test_a_document_behind_a_wall_is_left_out(self):
        other = self.corpus.add_document(
            document=self.text_document("Memo"), user=self.owner
        )[0]
        self.analysis.analyzed_documents.add(other)
        barriers.screen("Conflict", parties=[self.editor], objects=[other])
        self.assertEqual(self.report(self.document, other), 1)
        self.assertIn(f"Skipped documents {other.pk}", self.analysis.import_log or "")
        self.assertEqual(
            Annotation.objects.get(analysis=self.analysis).document, self.document
        )


class AdministratorsRunTests(RunCase):
    """Superusers may run an analyzer on any corpus they can read, but not past a hold."""

    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_superuser("runner", password="x")
        grant(self.admin, self.corpus, [P.READ])
        self.analysis = Analysis.objects.create(
            analyzer=self.analyzer, analyzed_corpus=self.corpus, creator=self.admin
        )

    def may_run(self) -> tuple[bool, bool]:
        """Before a run starts, and while one waits."""
        service = AnalysisLifecycleService
        corpus = service.runnable_corpus(self.admin, self.corpus.pk)
        return corpus is not None, service.still_allowed(self.analysis)

    @enforced
    def test_a_hold_binds_them_as_well(self):
        self.assertEqual(self.may_run(), (True, True))
        barriers.hold(
            "Litigation",
            objects=[self.corpus],
            permissions=["corpuses.update_corpus"],
        )
        self.assertEqual(self.may_run(), (False, False))

    @enforced
    def test_a_hold_on_deletion_alone_does_not_matter(self):
        barriers.hold(
            "Litigation",
            objects=[self.corpus],
            permissions=["corpuses.remove_corpus"],
        )
        self.assertEqual(self.may_run(), (True, True))


class ArticleVersionTests(RunCase):
    """The article of a corpus is a document, so a wall can be around it alone."""

    QUERY = """query ($id: ID!) { corpus(id: $id) {
        readmeCamlDocument { id } descriptionRevisions { snapshot }
    } }"""

    def setUp(self):
        super().setUp()
        for body in ("First", "Second"):
            with self.captureOnCommitCallbacks(execute=True):
                CorpusService.update_description(self.owner, self.corpus, body)
        self.corpus.refresh_from_db()

    def shown(self, user) -> list[str]:
        gid = to_global_id("CorpusType", self.corpus.pk)
        corpus = execute_as(user, self.QUERY, id=gid)["corpus"]
        return [each["snapshot"] for each in corpus["descriptionRevisions"]]

    def test_readers_see_the_current_version_and_the_owner_all_of_them(self):
        self.assertEqual(self.shown(self.reader), ["Second"])
        self.assertEqual(self.shown(self.owner), ["Second", "First"])

    def test_without_walls_the_owner_costs_no_query(self):
        versions = [self.corpus.readme_caml_document]
        with self.assertNumQueries(0):
            shown = CorpusDocumentService.readable_article_versions(
                self.owner, self.corpus, versions
            )
        self.assertEqual(shown, versions)

    @enforced
    def test_a_wall_hides_the_text_from_both(self):
        versions = Document.objects.filter(
            version_tree_id=self.corpus.readme_caml_document.version_tree_id
        )
        barriers.screen(
            "Conflict", parties=[self.reader, self.owner], objects=list(versions)
        )
        self.assertEqual(self.shown(self.reader), [])
        self.assertEqual(self.shown(self.owner), [])


class AffectedObjectTests(RunCase):
    """The log of a run names what it made. Not everyone who sees the run can open it."""

    QUERY = """query ($id: ID!) { corpusActionExecutions(corpusId: $id) {
        edges { node { affectedObjects } }
    } }"""

    def setUp(self):
        super().setUp()
        self.editor = User.objects.create_user("uploader")
        grant(self.editor, self.corpus, [P.READ, P.UPDATE])
        grant(self.editor, self.document, [P.READ])
        self.schema = Fieldset.objects.create(name="Private", creator=self.owner)
        Column.objects.create(
            name="Project Falcon",
            fieldset=self.schema,
            output_type="str",
            query="?",
            creator=self.owner,
        )
        self.action = CorpusAction.objects.create(
            name="Extract",
            corpus=self.corpus,
            fieldset=self.schema,
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
            creator=self.owner,
        )
        process_corpus_action(
            corpus_id=self.corpus.pk,
            document_ids=[self.document.pk],
            user_id=self.editor.pk,
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
        )
        self.run_ = CorpusActionExecution.objects.get(corpus=self.corpus)
        self.assertEqual(
            [entry["type"] for entry in self.run_.affected_objects],
            ["extract", "datacell"],
        )

    def shown(self, user) -> str:
        gid = to_global_id("CorpusType", self.corpus.pk)
        edges = execute_as(user, self.QUERY, id=gid)["corpusActionExecutions"]["edges"]
        return str([edge["node"]["affectedObjects"] for edge in edges])

    def test_a_private_schema_is_not_named(self):
        self.assertEqual(self.shown(self.editor), "[[]]")

    def test_whoever_can_open_the_extract_sees_it(self):
        assert self.run_.extract is not None
        grant(self.editor, self.run_.extract, [P.READ])
        self.assertIn("Project Falcon", self.shown(self.editor))

    def test_an_export_follows_the_same_rule(self):
        for row in (self.action, self.schema):  # An export takes these for the run.
            grant(self.editor, row, [P.READ])
        trail = package_action_trail(
            self.corpus, user=self.editor, include_executions=True
        )
        self.assertEqual([run["affected_objects"] for run in trail["executions"]], [[]])


@enforced
class AgentDocumentTests(RunCase):
    """An agent lives as long as its socket, and its tools look at the corpus anew."""

    def titles(self, context, **filters) -> list[str]:
        found = async_to_sync(context.current_documents)(**filters)
        return [document.title for document in found]

    def test_a_document_that_is_gone_or_behind_a_wall(self):
        memo = self.corpus.add_document(
            document=self.text_document("Memo"), user=self.owner
        )[0]
        context = CorpusAgentContext(
            corpus=self.corpus, config=AgentConfig(user_id=self.reader.pk)
        )
        async_to_sync(context.initialize)()
        self.assertCountEqual(self.titles(context), ["Lease", "Memo"])
        barriers.screen("Conflict", parties=[self.reader], objects=[memo])
        self.assertEqual(self.titles(context), ["Lease"])
        self.assertEqual(self.titles(context, pk=memo.pk), [])
        self.corpus.remove_document(document=self.document, user=self.owner)
        self.assertEqual(self.titles(context), [])

    def test_an_analysis_leaves_out_what_is_behind_a_wall(self):
        grant(self.reader, self.corpus, [P.READ, P.UPDATE])
        memo = self.corpus.add_document(
            document=self.text_document("Memo"), user=self.owner
        )[0]
        barriers.screen("Conflict", parties=[self.reader], objects=[memo])
        options: dict[str, Any] = {
            "corpus_id": self.corpus.pk,
            "analyzer_id": self.analyzer.pk,
            "user_id": self.reader.pk,
        }
        with patch(
            "opencontractserver.llms.tools.core_tools.extracts_and_analyzers"
            ".process_analyzer",
            return_value=Analysis(pk=1),
        ) as run:
            start_analysis(**options)
            self.assertEqual(run.call_args.kwargs["document_ids"], [self.document.pk])
            with self.assertRaises(ValueError):
                start_analysis(**options, document_ids=[memo.pk])
            with self.assertRaises(ValueError):
                start_analysis(**options, document_id=memo.pk)


@enforced
class AgentToolTests(TransactionTestCase):
    """The tools of a chat that was opened before the wall went up."""

    def test_they_do_not_name_what_is_closed_now(self):
        owner = User.objects.create_user("tool-owner")
        reader = User.objects.create_user("tool-reader")
        corpus = Corpus.objects.create(title="Deals", creator=owner)
        lease, memo = (
            corpus.add_document(
                document=Document.objects.create(title=title, creator=owner),
                user=owner,
            )[0]
            for title in ("Lease", "Memo")
        )
        grant(reader, corpus, [P.READ])

        async def no_events(question):
            for event in list[Any]():
                yield event

        with (
            patch(
                "opencontractserver.llms.agents.pydantic_ai_agents.abuild_agent_model",
                return_value=TestModel(call_tools=[]),
            ),
            patch.object(
                agents,
                "for_document",
                new_callable=AsyncMock,
                return_value=MagicMock(stream=no_events),
            ) as delegate,
        ):
            agent: Any = async_to_sync(agents.for_corpus)(
                corpus=corpus,
                user_id=reader.pk,
                persist=False,
                model="openai:gpt-4o",
                embedder="no.embedding",
            )
            tools = _get_function_tools(agent.pydantic_ai_agent)
            context = MagicMock(deps=agent.agent_deps)

            def call(name, **arguments):
                return async_to_sync(tools[name].function)(context, **arguments)

            def ask(document):
                return call("ask_document", document_id=document.pk, question="?")

            def titles():
                return {each["title"] for each in call("list_documents")}

            self.assertEqual(titles(), {"Lease", "Memo"})
            ask(memo)
            delegate.assert_awaited_once()
            delegate.reset_mock()
            barriers.screen("Conflict", parties=[reader], objects=[memo])
            self.assertEqual(titles(), {"Lease"})
            answer = ask(memo)["answer"]
            self.assertIn("does not belong", answer)
            self.assertNotIn("Memo", answer)
            delegate.assert_not_awaited()
            ask(lease)
            delegate.assert_awaited_once()


class PipelineTests(RunCase):
    """A wall stops people. It does not stop the pipeline."""

    @enforced
    def test_a_document_of_somebody_behind_a_wall_is_processed(self):
        barriers.screen("Conflict", parties=[self.owner], objects=[self.corpus])
        self.assertFalse(self.document.user_can(self.owner, P.READ))
        self.assertEqual(_processing_refusal(self.document, self.owner.pk), "")

    def test_it_still_refuses_what_a_caller_forgot_to_check(self):
        outsider = User.objects.create_user("outsider")
        self.assertIn("lacks", _processing_refusal(self.document, outsider.pk))
        self.assertIn("Invalid", _processing_refusal(self.document, 0))
        User.objects.filter(pk=self.owner.pk).update(is_active=False)
        self.assertIn("Invalid", _processing_refusal(self.document, self.owner.pk))

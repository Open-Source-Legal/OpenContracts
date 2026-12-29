"""Places next to the access rules that have to follow them.

An import, the report of an analyzer, the memory of an agent and the log of a run each
pass on what a rule decided earlier, or for somebody else.
"""

from typing import Any
from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.contrib.auth.models import AnonymousUser
from django.test import override_settings
from walls import barriers

from opencontractserver.analyzer.models import Analysis
from opencontractserver.analyzer.services import AnalysisLifecycleService
from opencontractserver.annotations.models import Annotation
from opencontractserver.conversations.models import ChatMessage, Conversation
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
    CorpusActionExecution,
    CorpusActionTrigger,
)
from opencontractserver.corpuses.services import CorpusService
from opencontractserver.documents.models import Document
from opencontractserver.extracts.models import Column, Fieldset
from opencontractserver.llms.agents.core_agents import AgentConfig, CorpusAgentContext
from opencontractserver.llms.tools.core_tools.extracts_and_analyzers import (
    start_analysis,
)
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

    def report(self, *documents) -> int:
        """How many annotations the results leave."""
        label = {
            "id": "1",
            "text": "Lease",
            "color": "#fff",
            "description": "",
            "icon": "tag",
            "label_type": "DOC_TYPE_LABEL",
        }
        results: Any = {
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
        import_analysis(self.editor.pk, self.analysis.pk, results)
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

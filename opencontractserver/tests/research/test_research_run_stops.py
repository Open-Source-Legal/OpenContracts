"""A research run, driven through its task with a scripted model."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TransactionTestCase, override_settings
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from walls import barriers

from opencontractserver.annotations.models import Annotation, AnnotationLabel
from opencontractserver.conversations.models import Conversation
from opencontractserver.corpuses.models import Corpus, CorpusGroup
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.research.models import ResearchReport
from opencontractserver.research.services.research_reports import ResearchReportService
from opencontractserver.tasks.research_tasks import run_deep_research
from opencontractserver.types.enums import JobStatus
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

User = get_user_model()
CLAUSE = "The tenant must indemnify the landlord for flood damage"
SEARCH = ("find_citable_passages", {"phrase": "indemnify"})
MORE_WORK = ("update_research_plan", {"plan": "go on"})


@override_settings(WALLS_ENFORCE_WALLS=True)
class ResearchRunTests(TransactionTestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="owner")
        self.actor = User.objects.create_user(username="actor")
        label = AnnotationLabel.objects.create(text="clause", creator=self.owner)
        self.corpora, self.passages, self.documents = [], [], []
        for title in ("Anchor", "Member"):
            corpus = Corpus.objects.create(title=title, creator=self.owner)
            set_permissions_for_obj_to_user(self.actor, corpus, [P.READ])
            # bulk_create sends no signals, so nothing is parsed or embedded.
            (document,) = Document.objects.bulk_create(
                [Document(title=title, slug=title.lower(), creator=self.owner)]
            )
            DocumentPath.objects.bulk_create(
                [
                    DocumentPath(
                        document=document,
                        corpus=corpus,
                        path="/lease",
                        version_number=1,
                        is_current=True,
                        is_deleted=False,
                        creator=self.owner,
                    )
                ]
            )
            self.corpora.append(corpus)
            self.documents.append(document)
            self.passages.append(
                Annotation.objects.create(
                    raw_text=f"{CLAUSE} at {title}",
                    json={},
                    page=1,
                    annotation_label=label,
                    creator=self.owner,
                    document=document,
                    corpus=corpus,
                )
            )
        self.group = CorpusGroup.objects.create(title="Both", creator=self.actor)
        self.group.corpora.add(*self.corpora)

    def run_script(self, *script, **fields):
        """Run the task. A callable step acts first, then returns a tool call."""
        self.report = ResearchReport.objects.create(
            title="R", prompt="?", corpus=self.corpora[0], creator=self.actor, **fields
        )
        steps = iter(script)
        self.turns = 0

        def respond(messages, info):
            self.turns += 1
            step = next(steps, None)
            if callable(step):
                step = step()
            if step is None:
                return ModelResponse(parts=[TextPart(f"Done: {CLAUSE}")])
            return ModelResponse(parts=[ToolCallPart(*step)])

        with patch(
            "opencontractserver.llms.agents.pydantic_ai_agents.abuild_agent_model",
            return_value=FunctionModel(respond),
        ):
            result = run_deep_research(self.report.pk)
        self.report.refresh_from_db()
        return result

    def record(self, index):
        return (
            "record_finding",
            {
                "claim": CLAUSE,
                "supporting_source_ids": [self.passages[index].pk],
            },
        )

    def finish(self, index):
        body = f'{CLAUSE} <cite ids="{self.passages[index].pk}"/>.'
        return (
            "finalize_report",
            {"executive_summary": "Summary.", "markdown_body": body},
        )

    def revoke(self, row):
        def step():
            set_permissions_for_obj_to_user(self.actor, row, [])
            return MORE_WORK

        return step

    def assert_stopped(self, result):
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(self.report.status, JobStatus.CANCELLED.value)
        self.assertEqual(self.report.content, "")
        self.assertIsNone(self.report.workspace_document)

    def test_a_run_finishes_and_saves_no_chat(self):
        self.run_script(SEARCH, self.record(0), self.finish(0))
        self.assertEqual(self.report.status, JobStatus.COMPLETED.value)
        self.assertIn(CLAUSE, self.report.content)
        self.assertEqual(self.report.cited_document_ids, [self.documents[0].pk])
        self.assertIsNotNone(self.report.workspace_document)
        self.assertFalse(Conversation.all_objects.exists())

    def test_losing_a_corpus_stops_the_run(self):
        for index in (0, 1):
            with self.subTest(corpus=self.corpora[index].title):
                for corpus in self.corpora:
                    set_permissions_for_obj_to_user(self.actor, corpus, [P.READ])
                result = self.run_script(
                    SEARCH,
                    self.record(index),
                    self.revoke(self.corpora[index]),
                    self.finish(index),
                    corpus_group=self.group,
                )
                self.assert_stopped(result)

    def test_a_wall_stops_the_run_at_the_latest_when_it_finishes(self):
        def wall_then_finish():
            barriers.screen("New", parties=[self.actor], objects=[self.documents[0]])
            return self.finish(0)

        self.assert_stopped(self.run_script(SEARCH, self.record(0), wall_then_finish))

    def test_a_cancel_stops_the_run(self):
        def cancel():
            ResearchReportService.request_cancel(
                self.actor, ResearchReport.objects.get(pk=self.report.pk)
            )
            return MORE_WORK

        result = self.run_script(SEARCH, self.record(0), cancel, self.finish(0))
        self.assert_stopped(result)
        self.assertEqual(self.turns, 3)

    def test_a_run_cancelled_in_the_queue_never_starts(self):
        self.assert_stopped(self.run_script(SEARCH, cancel_requested=True))
        self.assertEqual(self.turns, 0)
        self.assertIsNone(self.report.started_at)

    def test_a_run_that_only_stops_talking_still_gets_a_report(self):
        self.run_script(SEARCH, self.record(0))
        self.assertEqual(self.report.status, JobStatus.COMPLETED.value)
        self.assertIn(CLAUSE, self.report.content)

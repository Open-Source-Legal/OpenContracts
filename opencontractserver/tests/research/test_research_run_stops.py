"""A research run, driven through its task with a scripted model."""

from unittest.mock import patch

from celery.exceptions import SoftTimeLimitExceeded
from django.contrib.auth import get_user_model
from django.test import TransactionTestCase, override_settings
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from walls import barriers
from walls.models import Wall

from opencontractserver.annotations.models import Annotation, AnnotationLabel
from opencontractserver.conversations.models import Conversation
from opencontractserver.corpuses.models import Corpus, CorpusGroup
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.notifications.models import Notification
from opencontractserver.research.models import ResearchReport
from opencontractserver.research.services.research_reports import ResearchReportService
from opencontractserver.tasks import research_tasks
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
        """Run the task. A callable step acts first, a list is several calls at once."""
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
            calls = step if isinstance(step, list) else [step]
            return ModelResponse(parts=[ToolCallPart(*call) for call in calls])

        with patch(
            "opencontractserver.llms.agents.pydantic_ai_agents.abuild_agent_model",
            return_value=FunctionModel(respond),
        ):
            result = research_tasks.run_deep_research(self.report.pk)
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

    def test_a_stopped_run_does_nothing_more(self):
        """The next tool call ends the run before it searches or stores anything."""
        note = "Quoted: " + CLAUSE
        stops = {
            "cancel": lambda: ResearchReport.objects.update(cancel_requested=True),
            "wall": lambda: barriers.screen(
                "New", parties=[self.actor], objects=[self.documents[0]]
            ),
            "creator left": lambda: User.objects.filter(pk=self.actor.pk).update(
                is_active=False
            ),
        }
        calls = (
            SEARCH,
            ("similarity_search", {"query": "flood"}),
            self.record(0),
            ("write_memory", {"key": "k", "content": note}),
            ("update_research_plan", {"plan": note}),
        )
        for reason, stop in stops.items():
            for call in calls:
                with self.subTest(reason=reason, tool=call[0]):

                    def stop_first(stop=stop, call=call):
                        stop()
                        return call

                    result = self.run_script(
                        SEARCH, self.record(0), stop_first, *[SEARCH] * 5
                    )
                    self.assert_stopped(result)
                    self.assertEqual(self.turns, 3)
                    self.assertEqual(len(self.report.findings), 1)
                    self.assertEqual(len(self.report.tool_call_log), 2)
                    self.assertNotIn(note, f"{self.report.memory}{self.report.plan}")
                    Wall.objects.all().delete()
                    User.objects.update(is_active=True)

    # -- two workers on one report --------------------------------------------
    def notices(self) -> list[str]:
        rows = Notification.objects.filter(recipient=self.actor)
        return list(rows.values_list("notification_type", flat=True))

    def test_only_the_worker_that_ends_the_run_announces_it(self):
        """Here the other one ends it, and does not get to its own notice."""
        service = ResearchReportService
        for end, status in (
            (service.mark_cancelled, JobStatus.CANCELLED),
            (lambda report: service.mark_failed(report, "x"), JobStatus.FAILED),
            (service.mark_completed, JobStatus.COMPLETED),
        ):
            for call in (MORE_WORK, self.finish(0), None):
                with self.subTest(status=status.value, call=call and call[0]):

                    def end_elsewhere(end=end, call=call):
                        end(ResearchReport.objects.get(pk=self.report.pk))
                        return call

                    result = self.run_script(SEARCH, self.record(0), end_elsewhere)
                    self.assertEqual(result["status"], "skipped_terminal")
                    self.assertEqual(self.report.status, status.value)
                    self.assertEqual(self.report.content, "")
                    self.assertEqual(self.notices(), [])

    def test_a_finding_sent_along_with_the_final_text_is_kept(self):
        """The model may call both at once, and they run side by side."""
        for together in (
            [self.record(0), self.finish(0)],
            [self.finish(0), self.record(0)],
        ):
            with self.subTest(first=together[0][0]):
                result = self.run_script(SEARCH, together)
                self.assertEqual(result["status"], "completed")
                self.assertEqual(self.report.status, JobStatus.COMPLETED.value)
                self.assertEqual(len(self.report.findings), 1)

    def test_a_tool_call_after_the_end_does_not_spoil_the_report(self):
        result = self.run_script(SEARCH, self.record(0), self.finish(0), MORE_WORK)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.report.status, JobStatus.COMPLETED.value)
        self.assertEqual(self.report.plan, "")
        self.assertEqual(self.notices(), ["RESEARCH_REPORT_COMPLETE"])

    def test_the_time_limit_does_not_undo_a_report_that_was_just_saved(self):
        run = research_tasks._run_deep_research_async

        async def run_out_of_time(report, **kwargs):
            await run(report, **kwargs)
            raise SoftTimeLimitExceeded

        with patch.object(research_tasks, "_run_deep_research_async", run_out_of_time):
            result = self.run_script(SEARCH, self.record(0), self.finish(0))
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.report.status, JobStatus.COMPLETED.value)
        self.assertEqual(self.notices(), ["RESEARCH_REPORT_COMPLETE"])

    def test_a_run_cancelled_in_the_queue_never_starts(self):
        self.assert_stopped(self.run_script(SEARCH, cancel_requested=True))
        self.assertEqual(self.turns, 0)
        self.assertIsNone(self.report.started_at)

    def test_a_run_that_only_stops_talking_still_gets_a_report(self):
        self.run_script(SEARCH, self.record(0))
        self.assertEqual(self.report.status, JobStatus.COMPLETED.value)
        self.assertIn(CLAUSE, self.report.content)

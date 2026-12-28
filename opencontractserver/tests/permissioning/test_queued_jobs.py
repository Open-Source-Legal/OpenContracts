"""A job may wait in a queue for long. It asks for the rights again when it starts."""

from contextlib import nullcontext
from typing import Any
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.test import TransactionTestCase
from walls import barriers

from opencontractserver.analyzer.models import Analysis, Analyzer, GremlinEngine
from opencontractserver.analyzer.services import AnalysisLifecycleService
from opencontractserver.annotations.models import Annotation, AnnotationLabel
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
    CorpusActionExecution,
    CorpusActionTrigger,
)
from opencontractserver.documents.models import (
    Document,
    DocumentAnalysisRow,
    DocumentPath,
)
from opencontractserver.enrichment.services import EnrichmentService
from opencontractserver.extracts.models import Fieldset
from opencontractserver.llms.tools.core_tools.extracts_and_analyzers import (
    start_analysis,
)
from opencontractserver.shared.decorators import (
    async_doc_analyzer_task,
    corpus_analyzer_task,
    doc_analyzer_task,
)
from opencontractserver.tasks.analyzer_tasks import mark_analysis_complete
from opencontractserver.tasks.analyzer_tasks import start_analysis as send_to_analyzer
from opencontractserver.tasks.corpus_tasks import (
    process_corpus_action,
    reembed_corpus,
    run_task_name_analyzer,
)
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.permissioning.test_ethical_walls import enforced
from opencontractserver.tests.permissioning.test_run_results import RunCase
from opencontractserver.types.enums import JobStatus
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

PUBLISH = """
    mutation ($id: String!) { makeAnalysisPublic(analysisId: $id) { ok message } }
"""
DELETE = "mutation ($id: String!) { deleteAnalysis(id: $id) { ok message } }"
REEMBED = """
    mutation ($id: String!) {
        reEmbedCorpus(corpusId: $id, newEmbedder: "new.Embedder") { ok message }
    }
"""


@doc_analyzer_task()
def label_in_turn(*args, **kwargs):
    return ["Contract"], [], [], True


@async_doc_analyzer_task()
async def label_asynchronously(*args, **kwargs):
    return ["Contract"], [], [], True


@corpus_analyzer_task()
def label_a_corpus(*args, corpus_id, analysis_id, **kwargs):
    AnnotationLabel.objects.create(
        text="From the corpus run", creator=Analysis.objects.get(pk=analysis_id).creator
    )
    return {"labels": 1}


@corpus_analyzer_task()
def fail_on_a_corpus(*args, **kwargs):
    raise ValueError("No labels")


class QueuedJobCase(RunCase):
    """``editor`` starts jobs on the corpus of ``owner``, and may lose the right to."""

    def setUp(self):
        super().setUp()
        # A migration makes an analyzer of every task, also of the ones above.
        Analyzer.objects.filter(task_name__startswith=f"{__name__}.").delete()
        self.editor = User.objects.create_user(username="editor")
        self.allow(P.READ, P.UPDATE)
        set_permissions_for_obj_to_user(self.editor, self.document, [P.READ])

    def allow(self, *actions):
        set_permissions_for_obj_to_user(self.editor, self.corpus, list(actions))

    def queue(self, start) -> list:
        """Run ``start``. What it queues waits in the list that this returns."""
        with self.captureOnCommitCallbacks() as waiting:
            start()
        self.assertTrue(waiting)
        return waiting

    def work_through(self, waiting):
        """A worker picks the jobs up, and what they queue in their turn."""
        for job in waiting:
            with self.captureOnCommitCallbacks(execute=True):
                job()


class AnalyzerJobTests(QueuedJobCase):
    TASKS: tuple[Any, ...] = (label_in_turn, label_a_corpus)

    def start(self, task, **targets):
        Analyzer.objects.filter(pk=self.analyzer.pk).update(task_name=task.name)
        targets = targets or {"corpus_pk": self.corpus.pk}

        def start():
            result = AnalysisLifecycleService.start_document_analysis(
                self.editor, analyzer_pk=self.analyzer.pk, **targets
            )
            self.assertTrue(result.ok, result.error)

        waiting = self.queue(start)
        return waiting, Analysis.objects.latest("pk")

    def results(self, analysis) -> int:
        corpus_run = AnnotationLabel.objects.filter(creator=analysis.creator)
        return (
            Annotation.objects.filter(analysis=analysis).count()
            + corpus_run.filter(text="From the corpus run").count()
        )

    def assert_refused(self, analysis, reason="may not run it any more"):
        analysis.refresh_from_db()
        self.assertEqual(self.results(analysis), 0)
        self.assertEqual(analysis.status, JobStatus.FAILED.value)
        self.assertIsNotNone(analysis.analysis_completed)
        self.assertIn(reason, analysis.error_message)

    def test_a_job_runs_for_whoever_still_may(self):
        for task in self.TASKS:
            with self.subTest(task.name):
                waiting, analysis = self.start(task)
                self.work_through(waiting)
                self.assertEqual(self.results(analysis), 1)

    def test_nothing_is_written_for_someone_who_lost_update_on_the_corpus(self):
        for task in self.TASKS:
            with self.subTest(task.name):
                self.allow(P.READ, P.UPDATE)
                waiting, analysis = self.start(task)
                self.allow(P.READ)
                self.work_through(waiting)
                self.assert_refused(analysis)

    def test_nor_for_a_deactivated_account_or_a_disabled_analyzer(self):
        for rows, field, before, after in (
            (User.objects.filter(pk=self.editor.pk), "is_active", True, False),
            (Analyzer.objects.filter(pk=self.analyzer.pk), "disabled", False, True),
            (Analyzer.objects.filter(pk=self.analyzer.pk), "is_public", True, False),
        ):
            with self.subTest(field):
                waiting, analysis = self.start(label_in_turn)
                rows.update(**{field: after})
                self.work_through(waiting)
                self.assert_refused(analysis)
                rows.update(**{field: before})

    def test_the_job_of_each_document_asks_as_well(self):
        """The run was let through, and its jobs wait once more."""
        for task in self.TASKS:
            with self.subTest(task.name):
                self.allow(P.READ, P.UPDATE)
                _waiting, analysis = self.start(task)
                jobs = self.queue(lambda: run_task_name_analyzer(analysis.pk))
                self.allow(P.READ)
                # One job for a whole corpus reports its failures by raising them.
                fails = task is label_a_corpus
                with self.assertRaises(ValueError) if fails else nullcontext():
                    self.work_through(jobs)
                self.assert_refused(analysis)

    def unshare(self):
        set_permissions_for_obj_to_user(self.editor, self.document, [])

    def trash(self):
        self.corpus.remove_document(document=self.document, user=self.owner)

    def test_a_document_that_is_not_open_any_more_is_left_out(self):
        """By itself it takes READ, and in a corpus it has to be there."""
        other = self.corpus.add_document(
            document=self.text_document("Memo"), user=self.owner
        )[0]
        by_itself = {"document_pk": self.document.pk}
        in_corpus = {"corpus_pk": self.corpus.pk, **by_itself}
        for targets, change in ((in_corpus, self.trash), (by_itself, self.unshare)):
            with self.subTest(**targets):
                waiting, analysis = self.start(label_in_turn, **targets)
                change()
                self.work_through(waiting)
                self.assert_refused(analysis, "Not in the corpus any more")
                self.assertIn(str(self.document.pk), analysis.import_log)
        waiting, analysis = self.start(label_in_turn)
        self.work_through(waiting)
        labels = Annotation.objects.filter(analysis=analysis)
        self.assertEqual([label.document for label in labels], [other])

    def test_reading_the_corpus_is_enough_for_a_document_in_it(self):
        """An agent starts a run on all documents, whoever they were shared with."""
        self.unshare()
        Analyzer.objects.filter(pk=self.analyzer.pk).update(
            task_name=label_in_turn.name  # type: ignore[attr-defined]
        )
        started: dict[str, Any] = {}
        waiting = self.queue(
            lambda: started.update(
                start_analysis(
                    corpus_id=self.corpus.pk,
                    analyzer_id=self.analyzer.pk,
                    user_id=self.editor.pk,
                )
            )
        )
        self.work_through(waiting)
        analysis = Analysis.objects.get(pk=started["analysis_id"])
        self.assertEqual(self.results(analysis), started["document_count"])

    def test_the_other_documents_of_a_run_do_not_hide_what_was_left_out(self):
        """The run was let through. One document goes before its own job starts."""
        action = self.labelling_action()
        other = self.corpus.add_document(
            document=self.text_document("Memo"), user=self.owner
        )[0]
        waiting = self.queue(
            lambda: process_corpus_action(
                self.corpus.pk,
                [self.document.pk, other.pk],
                self.owner.pk,
                action.trigger,
            )
        )
        jobs = []
        for job in waiting:
            with self.captureOnCommitCallbacks() as queued:
                job()
            jobs += queued
        self.trash()
        self.work_through(jobs)
        executions = CorpusActionExecution.objects.filter(corpus_action=action)
        self.assertEqual(
            dict(executions.values_list("document", "status")),
            {
                self.document.pk: CorpusActionExecution.Status.SKIPPED,
                other.pk: CorpusActionExecution.Status.COMPLETED,
            },
        )
        analysis = executions[0].analysis
        self.assertIn(f"Skipped documents {self.document.pk}:", analysis.import_log)
        self.assertEqual(self.results(analysis), 1)
        self.assertEqual(list(analysis.analyzed_documents.all()), [other])

    def test_a_document_that_works_does_not_hide_one_that_does_not(self):
        analysis = Analysis.objects.create(
            analyzer=self.analyzer, analyzed_corpus=self.corpus, creator=self.editor
        )
        for message, passed in (("No text", False), ("All is well", True)):
            AnalysisLifecycleService.record_outcome(analysis, message, passed=passed)
        analysis.refresh_from_db()
        self.assertEqual(analysis.error_message, "No text")
        self.assertEqual(analysis.result_message, "All is well")

    def test_a_job_that_ends_later_does_not_hide_a_refusal(self):
        """It has a copy of the analysis from before the refusal."""

        def refused_meanwhile(*args, analysis_id, **kwargs):
            AnalysisLifecycleService.refuse_run(Analysis.objects.get(pk=analysis_id))
            return [], [], [], True, "All is well"

        analysis = Analysis.objects.create(
            analyzer=self.analyzer, analyzed_corpus=self.corpus, creator=self.editor
        )
        task: Any = doc_analyzer_task()(refused_meanwhile)
        task.apply(
            kwargs={
                "doc_id": self.document.pk,
                "corpus_id": self.corpus.pk,
                "analysis_id": analysis.pk,
            }
        ).get()
        self.assert_refused(analysis)

    def test_a_corpus_job_ends_its_run_when_the_corpus_is_closed(self):
        """Else the run counts as active, and nobody can start another."""
        _waiting, analysis = self.start(label_a_corpus)
        jobs = self.queue(lambda: run_task_name_analyzer(analysis.pk))
        self.allow()
        with self.assertRaisesMessage(ValueError, "may not run it any more"):
            self.work_through(jobs)
        self.assert_refused(analysis)

    def test_input_that_takes_an_administrator_is_checked_again(self):
        analyzer = EnrichmentService.get_or_create_analyzer(self.owner.pk)
        admin = User.objects.create_superuser(username="librarian", password="x")
        set_permissions_for_obj_to_user(admin, self.corpus, [P.READ, P.UPDATE])
        with patch.object(EnrichmentService, "apply", return_value={}) as apply:
            for demoted in (False, True):
                waiting = self.queue(
                    lambda: AnalysisLifecycleService.start_document_analysis(
                        admin,
                        analyzer_pk=analyzer.pk,
                        corpus_pk=self.corpus.pk,
                        analysis_input_data={"use_llm": True},
                    )
                )
                if demoted:
                    User.objects.filter(pk=admin.pk).update(is_superuser=False)
                with self.assertRaises(ValueError) if demoted else nullcontext():
                    self.work_through(waiting)
                self.assertEqual(apply.call_count, 1)
        self.assert_refused(Analysis.objects.latest("pk"))

    def labelling_action(self, **fields) -> CorpusAction:
        Analyzer.objects.filter(pk=self.analyzer.pk).update(
            task_name=label_in_turn.name  # type: ignore[attr-defined]
        )
        return CorpusAction.objects.create(
            name="Label",
            corpus=self.corpus,
            analyzer=self.analyzer,
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
            creator=self.editor,
            **fields,
        )

    def test_the_run_of_an_action_rests_on_its_installer(self):
        """The uploader needs no more than READ, and the installer may lose UPDATE."""
        action = self.labelling_action()
        set_permissions_for_obj_to_user(self.reader, self.document, [P.READ])
        completed = CorpusActionExecution.Status.COMPLETED
        failed = CorpusActionExecution.Status.FAILED
        for actions, disabled, results, status in (
            ([P.READ, P.UPDATE], False, 1, completed),
            ([P.READ], False, 0, failed),
            ([P.READ, P.UPDATE], True, 0, failed),
        ):
            with self.subTest(actions=actions, disabled=disabled):
                self.allow(P.READ, P.UPDATE)
                waiting = self.queue(
                    lambda: process_corpus_action(
                        self.corpus.pk,
                        [self.document.pk],
                        self.reader.pk,
                        action.trigger,
                    )
                )
                self.allow(*actions)
                CorpusAction.objects.filter(pk=action.pk).update(disabled=disabled)
                self.work_through(waiting)
                execution = CorpusActionExecution.objects.latest("pk")
                self.assertEqual(self.results(execution.analysis), results)
                self.assertEqual(execution.status, status)

    def test_an_external_analyzer_is_sent_nothing(self):
        engine = GremlinEngine.objects.create(url="http://gremlin", creator=self.owner)
        external = Analyzer.objects.create(
            id="external",
            description="",
            host_gremlin=engine,
            creator=self.owner,
            is_public=True,
        )

        def start(**targets) -> tuple[Any, Analysis]:
            waiting = self.queue(
                lambda: AnalysisLifecycleService.start_document_analysis(
                    self.editor, analyzer_pk=external.pk, **targets
                )
            )
            return waiting, Analysis.objects.latest("pk")

        whole, one = {"corpus_pk": self.corpus.pk}, {"document_pk": self.document.pk}
        with patch("opencontractserver.tasks.analyzer_tasks.run_analysis") as send:
            for targets in (whole, one):
                self.work_through(start(**targets)[0])
            self.assertEqual(send.call_count, 2)

            waiting, analysis = start(**whole)
            self.allow(P.READ)
            self.work_through(waiting)
            self.assert_refused(analysis)

            waiting, analysis = start(**one)
            self.unshare()
            self.work_through(waiting)
            self.assert_refused(analysis, "Not in the corpus any more")
            self.assertEqual(send.call_count, 2)

    @enforced
    def test_an_external_analyzer_is_not_sent_what_is_behind_a_wall(self):
        """A run on a whole corpus names no documents."""
        engine = GremlinEngine.objects.create(url="http://gremlin", creator=self.owner)
        external = Analyzer.objects.create(
            id="external", host_gremlin=engine, creator=self.owner, is_public=True
        )
        other = self.corpus.add_document(
            document=self.text_document("Memo"), user=self.owner
        )[0]
        barriers.screen("Acme", objects=[self.document], parties=[self.editor])
        waiting = self.queue(
            lambda: AnalysisLifecycleService.start_document_analysis(
                self.editor, analyzer_pk=external.pk, corpus_pk=self.corpus.pk
            )
        )
        with patch("opencontractserver.tasks.analyzer_tasks.run_analysis") as send:
            self.work_through(waiting)
        analysis = Analysis.objects.latest("pk")
        send.assert_called_once_with(analysis_id=analysis.pk, doc_ids=[other.pk])
        self.assertIn(
            f"Skipped documents {self.document.pk}:", analysis.import_log or ""
        )

        # Nothing is left to send, and an empty list would mean the whole corpus.
        DocumentPath.objects.filter(corpus=self.corpus).update(is_deleted=True)
        with patch("opencontractserver.tasks.analyzer_tasks.run_analysis") as send:
            self.assertTrue(send_to_analyzer(analysis.pk))
        send.assert_not_called()
        analysis.refresh_from_db()
        self.assertIsNotNone(analysis.analysis_completed)
        self.assertEqual(analysis.status, JobStatus.COMPLETED.value)

    def test_a_callback_that_an_earlier_version_queued_still_ends_the_run(self):
        analysis = Analysis.objects.create(
            analyzer=self.analyzer, analyzed_corpus=self.corpus, creator=self.owner
        )
        left_out = self.corpus.add_document(
            document=self.text_document("Memo"), user=self.owner
        )[0]
        DocumentAnalysisRow.objects.create(
            document=self.document, analysis=analysis, creator=self.owner
        )
        mark_analysis_complete(
            analysis_id=analysis.pk, doc_ids=[self.document.pk, left_out.pk]
        )
        analysis.refresh_from_db()
        self.assertIsNotNone(analysis.analysis_completed)
        self.assertEqual(list(analysis.analyzed_documents.all()), [self.document])

    def test_the_run_of_an_action_stops_when_it_gets_another_analyzer(self):
        """The one who caused it could still start the old analyzer themselves."""
        action = self.labelling_action()
        schema = Fieldset.objects.create(name="Terms", creator=self.owner)
        for changes in (
            {"analyzer": EnrichmentService.get_or_create_analyzer(self.owner.pk)},
            {"analyzer": None, "fieldset": schema},
            {"disabled": True},
        ):
            with self.subTest(changes=changes):
                waiting = self.queue(
                    lambda: process_corpus_action(
                        self.corpus.pk, [self.document.pk], self.owner.pk, None
                    )
                )
                CorpusAction.objects.filter(pk=action.pk).update(**changes)
                self.work_through(waiting)
                self.assert_refused(Analysis.objects.latest("pk"))
                CorpusAction.objects.filter(pk=action.pk).update(
                    analyzer=self.analyzer, fieldset=None, disabled=False
                )

    def test_the_run_of_an_action_stops_when_it_is_for_another_corpus_only(self):
        """An administrator made it for all corpuses, and then only for its own."""
        action = self.labelling_action()
        admin = User.objects.create_superuser(username="installer", password="pw")
        elsewhere = Corpus.objects.create(title="Elsewhere", creator=admin)
        for for_all, results in ((True, 1), (False, 0)):
            with self.subTest(for_all=for_all):
                CorpusAction.objects.filter(pk=action.pk).update(
                    creator=admin, corpus=elsewhere, run_on_all_corpuses=True
                )
                waiting = self.queue(
                    lambda: process_corpus_action(
                        self.corpus.pk, [self.document.pk], self.owner.pk, None
                    )
                )
                CorpusAction.objects.filter(pk=action.pk).update(
                    run_on_all_corpuses=for_all
                )
                self.work_through(waiting)
                analysis = Analysis.objects.latest("pk")
                self.assertEqual(self.results(analysis), results)
                if not for_all:
                    self.assert_refused(analysis)

    def test_an_action_on_the_whole_corpus_ends_with_its_run(self):
        action = self.labelling_action()
        for task, status in (
            (label_a_corpus, CorpusActionExecution.Status.COMPLETED),
            (fail_on_a_corpus, CorpusActionExecution.Status.FAILED),
        ):
            with self.subTest(status=status):
                Analyzer.objects.filter(pk=self.analyzer.pk).update(
                    task_name=task.name  # type: ignore[attr-defined]
                )
                waiting = self.queue(
                    lambda: process_corpus_action(
                        self.corpus.pk, [self.document.pk], self.owner.pk, None
                    )
                )
                fails = task is fail_on_a_corpus
                with self.assertRaises(ValueError) if fails else nullcontext():
                    self.work_through(waiting)
                execution = action.executions.latest("pk")
                self.assertEqual(execution.status, status)
                self.assertEqual("No labels" in execution.error_message, fails)
                self.assertIsNotNone(execution.completed_at)


class AsyncAnalyzerJobTests(TransactionTestCase):
    """The event loop of such a job uses a connection of its own."""

    def test_an_asynchronous_job_asks_too(self):
        user = User.objects.create_user(username="async-reader")
        document = Document.objects.create(
            title="Lease",
            file_type="text/plain",
            txt_extract_file=ContentFile(b"Lease", name="lease.txt"),
            creator=User.objects.create_user(username="async-owner"),
        )
        for actions, results in (([P.READ], 1), ([], 0)):
            with self.subTest(actions=actions):
                analysis = Analysis.objects.create(
                    analyzer=Analyzer.objects.get_or_create(
                        id="async", task_name="not.used", creator=user
                    )[0],
                    creator=user,
                )
                set_permissions_for_obj_to_user(user, document, actions)
                label_asynchronously.apply(  # type: ignore[attr-defined]
                    kwargs={"doc_id": document.pk, "analysis_id": analysis.pk}
                ).get()
                rows = Annotation.objects.filter(analysis=analysis)
                self.assertEqual(rows.count(), results)
                analysis.refresh_from_db()
                self.assertEqual(bool(analysis.error_message), not results)


class RefusedAtOnceTests(TransactionTestCase):
    """A worker can be faster than the task that started the run."""

    def test_the_executions_of_a_corpus_action_end_with_their_run(self):
        owner = User.objects.create_user(username="fast-owner")
        corpus = Corpus.objects.create(title="Deals", creator=owner)
        document = Document.objects.create(title="Lease", creator=owner)
        document = corpus.add_document(document=document, user=owner)[0]
        action = CorpusAction.objects.create(
            name="Label",
            corpus=corpus,
            analyzer=Analyzer.objects.create(
                id="fast", task_name=label_in_turn.name, creator=owner  # type: ignore[attr-defined]
            ),
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
            creator=owner,
        )
        with patch.object(
            AnalysisLifecycleService, "still_allowed", return_value=False
        ):
            process_corpus_action(corpus.pk, [document.pk], owner.pk, action.trigger)
        execution = CorpusActionExecution.objects.get(corpus_action=action)
        self.assertEqual(execution.status, CorpusActionExecution.Status.FAILED)
        assert execution.analysis is not None
        self.assertEqual(execution.analysis.status, JobStatus.FAILED.value)
        self.assertEqual(execution.error_message, execution.analysis.error_message)


class DeleteAnalysisJobTests(QueuedJobCase):
    def delete(self, meanwhile) -> bool:
        """Whether an analysis is gone if ``meanwhile`` happens in between."""
        analysis = Analysis.objects.create(
            analyzer=self.analyzer, analyzed_corpus=self.corpus, creator=self.owner
        )
        set_permissions_for_obj_to_user(self.editor, analysis, [P.CRUD])
        Annotation.objects.create(
            analysis=analysis,
            document=self.document,
            corpus=self.corpus,
            creator=self.owner,
        )
        with patch(
            "opencontractserver.tasks.delete_analysis_and_annotations_task.si"
        ) as queued:
            data = execute_as(
                self.editor, DELETE, id=to_global_id("AnalysisType", analysis.pk)
            )
        self.assertTrue(data["deleteAnalysis"]["ok"])
        from opencontractserver.tasks import delete_analysis_and_annotations_task

        meanwhile(analysis)
        delete_analysis_and_annotations_task(**queued.call_args.kwargs)
        gone = not Analysis.objects.filter(pk=analysis.pk).exists()
        self.assertEqual(
            Annotation.objects.filter(analysis=analysis).exists(), not gone
        )
        return gone

    def test_it_is_deleted_only_for_someone_who_still_may(self):
        def revoke(analysis):
            set_permissions_for_obj_to_user(self.editor, analysis, [P.READ])

        def lock(analysis):
            Analysis.objects.filter(pk=analysis.pk).update(user_lock=self.owner)

        def deactivate(analysis):
            User.objects.filter(pk=self.editor.pk).update(is_active=False)

        self.assertTrue(self.delete(lambda analysis: None))
        for meanwhile in (revoke, lock, deactivate):
            with self.subTest(meanwhile.__name__):
                self.assertFalse(self.delete(meanwhile))

    @enforced
    def test_a_legal_hold_that_arrives_first_keeps_it(self):
        def hold(analysis):
            barriers.hold(
                "Hold",
                objects=[self.document],
                permissions=["documents.remove_document"],
            )

        self.assertFalse(self.delete(hold))


class ReembedJobTests(QueuedJobCase):
    @enforced
    def test_a_creator_who_is_walled_off_meanwhile_changes_nothing(self):
        def reembed(meanwhile) -> Corpus:
            Corpus.objects.filter(pk=self.corpus.pk).update(
                preferred_embedder="old.Embedder", backend_lock=False, error=False
            )
            name = "opencontractserver.pipeline.utils.get_component_by_name"
            from opencontractserver.pipeline.base.embedder import BaseEmbedder

            embedder = type("Fake", (BaseEmbedder,), {"vector_size": 384})
            with (
                patch(name, return_value=embedder),
                patch(
                    "opencontractserver.tasks.corpus_tasks.reembed_corpus.delay"
                ) as queued,
                self.captureOnCommitCallbacks(execute=True),
            ):
                data = execute_as(
                    self.owner, REEMBED, id=to_global_id("CorpusType", self.corpus.pk)
                )
            self.assertTrue(data["reEmbedCorpus"]["ok"], data)
            meanwhile()
            with patch(
                "opencontractserver.tasks.embeddings_task."
                "calculate_embeddings_for_annotation_batch.delay"
            ):
                reembed_corpus(**queued.call_args.kwargs)
            corpus = Corpus.objects.get(pk=self.corpus.pk)
            self.assertFalse(corpus.backend_lock)
            self.assertFalse(corpus.error)
            return corpus

        def hold():
            barriers.hold(
                "Hold", objects=[self.corpus], permissions=["corpuses.update_corpus"]
            )

        self.assertEqual(reembed(lambda: None).preferred_embedder, "new.Embedder")
        self.assertEqual(reembed(hold).preferred_embedder, "old.Embedder")


class PublishAnalysisTests(QueuedJobCase):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_superuser(username="admin-1", password="x")
        self.analysis = Analysis.objects.create(
            analyzer=self.analyzer, analyzed_corpus=self.corpus, creator=self.owner
        )
        self.annotation = Annotation.objects.create(
            analysis=self.analysis,
            document=self.document,
            corpus=self.corpus,
            creator=self.owner,
        )

    def share(self, *actions):
        for row in (self.corpus, self.analysis):
            set_permissions_for_obj_to_user(self.admin, row, list(actions))

    def publish(self, user=None, pk=None) -> dict:
        row_id = to_global_id("AnalysisType", self.analysis.pk if pk is None else pk)
        return execute_as(user or self.admin, PUBLISH, id=row_id)["makeAnalysisPublic"]

    def is_public(self) -> bool:
        self.analysis.refresh_from_db()
        self.annotation.refresh_from_db()
        self.assertFalse(self.analysis.backend_lock)
        self.assertEqual(self.analysis.is_public, self.annotation.is_public)
        return self.analysis.is_public

    def test_an_administrator_publishes_what_they_can_read(self):
        missing = self.publish(pk=0)
        self.assertFalse(missing["ok"])
        self.assertIn("not found", missing["message"])
        # One that they cannot read looks the same.
        self.assertEqual(self.publish(), missing)
        self.assertFalse(self.is_public())

        self.share(P.READ)
        self.assertTrue(self.publish()["ok"])
        self.assertTrue(self.is_public())

    def test_nobody_else_publishes_an_analysis(self):
        for user in (self.owner, self.editor):
            with self.assertRaisesMessage(AssertionError, "do not have permission"):
                self.publish(user)
            result = AnalysisLifecycleService.make_public(user, self.analysis.pk)
            self.assertFalse(result.ok)
        self.assertFalse(self.is_public())

    @enforced
    def test_a_wall_stops_an_administrator(self):
        self.share(P.ALL)
        for wall in (
            barriers.screen("Acme", objects=[self.corpus], parties=[self.admin]),
            barriers.hold(
                "Hold",
                objects=[self.analysis],
                permissions=["analyzer.permission_analysis"],
            ),
        ):
            with self.subTest(wall.name):
                self.assertFalse(self.publish()["ok"])
                self.assertFalse(self.is_public())
            wall.delete()

    def test_the_job_asks_again(self):
        from opencontractserver.tasks.permissioning_tasks import (
            make_analysis_public_task,
        )

        def unshare():
            self.share()

        def demote():
            User.objects.filter(pk=self.admin.pk).update(is_superuser=False)

        def deactivate():
            User.objects.filter(pk=self.admin.pk).update(is_active=False)

        for meanwhile in (unshare, demote, deactivate):
            with self.subTest(meanwhile.__name__):
                User.objects.filter(pk=self.admin.pk).update(
                    is_superuser=True, is_active=True
                )
                self.admin = User.objects.get(pk=self.admin.pk)
                self.share(P.READ)
                with patch(
                    "opencontractserver.tasks.permissioning_tasks"
                    ".make_analysis_public_task.si"
                ) as queued:
                    self.assertTrue(self.publish()["ok"])
                meanwhile()
                result = make_analysis_public_task(**queued.call_args.kwargs)
                self.assertFalse(result["ok"])
                self.assertFalse(self.is_public())

"""What the lite profile does at start with work a stopped server left behind.

``opencontractserver/tests/lite/test_restart.py`` kills a real server.
"""

from __future__ import annotations

from typing import Any
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import (
    Annotation,
    AnnotationLabel,
    Relationship,
    StructuralAnnotationSet,
)
from opencontractserver.constants.annotations import OC_SUBTREE_GROUP_LABEL_NAME
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import (
    Document,
    DocumentPath,
    DocumentProcessingStatus,
)
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.lite import recovery
from opencontractserver.research.models import ResearchReport
from opencontractserver.tasks import doc_tasks, research_tasks
from opencontractserver.types.enums import JobStatus
from opencontractserver.users.models import UserExport
from opencontractserver.utils.structural_sets import create_structural_annotation_set

User = get_user_model()

PENDING = DocumentProcessingStatus.PENDING
PROCESSING = DocumentProcessingStatus.PROCESSING
COMPLETED = DocumentProcessingStatus.COMPLETED
FAILED = DocumentProcessingStatus.FAILED


class _RecoveryTestCase(TestCase):
    user: Any

    def setUp(self):
        self.user = User.objects.create_user(username="recovering", password="x")

    def document(self, title="Lease", **fields) -> Document:
        return Document.objects.create(title=title, creator=self.user, **fields)


class InterruptedDocumentTests(_RecoveryTestCase):
    def _recover(self):
        """Run recovery; return the pipelines and finishing chains it queued."""
        with mock.patch.object(doc_tasks, "chain") as pipeline, mock.patch.object(
            recovery, "chain"
        ) as finish:
            recovery._resume_documents()
        return pipeline, finish

    def _state(self, document: Document):
        document.refresh_from_db()
        return document.processing_status, document.backend_lock

    def test_a_queued_document_is_queued_again(self):
        document = self.document(backend_lock=True, processing_status=PENDING)
        pipeline, _ = self._recover()
        pipeline.return_value.apply_async.assert_called_once()
        self.assertEqual(self._state(document), (PENDING, True))
        # It never started, so however often this happens it is not to blame.
        self.assertEqual(document.processing_error, "")

    def test_a_half_parsed_document_starts_over_without_its_leftovers(self):
        document = self.document(backend_lock=True, processing_status=PROCESSING)
        label = AnnotationLabel.objects.create(text="Title", creator=self.user)

        def annotate(**fields):
            return Annotation.objects.create(
                document=document,
                creator=self.user,
                annotation_label=label,
                raw_text="x",
                **fields,
            )

        annotate(structural=True)
        Relationship.objects.create(
            document=document, creator=self.user, structural=True
        )
        by_a_person = annotate(structural=False)

        pipeline, _ = self._recover()

        pipeline.return_value.apply_async.assert_called_once()
        self.assertEqual(self._state(document), (PENDING, True))
        self.assertEqual(list(document.doc_annotations.all()), [by_a_person])
        self.assertFalse(Relationship.objects.filter(document=document).exists())

    def test_a_document_that_stops_the_server_twice_is_not_tried_again(self):
        """With a restart policy it would otherwise take the server down forever."""
        document = self.document(backend_lock=True, processing_status=PROCESSING)
        self._recover()
        # The worker picks it up, and the server dies again.
        Document.objects.filter(pk=document.pk).update(processing_status=PROCESSING)
        pipeline, _ = self._recover()
        pipeline.return_value.apply_async.assert_not_called()
        self.assertEqual(self._state(document), (FAILED, True))
        self.assertIn("server stopped", document.processing_error)

        # A person still can, and starts with a clean slate.
        with mock.patch.object(doc_tasks, "chain"):
            result = doc_tasks.retry_document_processing(self.user.pk, document.pk)
        self.assertEqual(result["status"], "queued")
        self.assertEqual(self._state(document), (PENDING, True))
        self.assertEqual(document.processing_error, "")

    def test_the_marker_is_cleared_when_the_document_completes(self):
        document = self.document(backend_lock=True, processing_status=PROCESSING)
        self._recover()
        doc_tasks.set_doc_lock_state(locked=False, doc_id=document.pk)
        self.assertEqual(self._state(document), (COMPLETED, False))
        self.assertEqual(document.processing_error, "")

    def test_a_parsed_document_is_only_finished(self):
        """Parsing it again would add its annotations a second time."""
        parsed = StructuralAnnotationSet.objects.create(
            content_hash="parsed", creator=self.user
        )
        document = self.document(
            backend_lock=True,
            processing_status=PROCESSING,
            structural_annotation_set=parsed,
        )
        pipeline, finish = self._recover()
        pipeline.assert_not_called()
        self.assertEqual(
            [step.task for step in finish.call_args.args],
            [
                "opencontractserver.tasks.doc_tasks.remap_pending_annotations",
                "opencontractserver.tasks.doc_tasks.set_doc_lock_state",
            ],
        )
        finish.return_value.apply_async.assert_called_once()
        self.assertEqual(self._state(document), (PROCESSING, True))

    def test_a_parse_cut_off_while_moving_its_rows_leaves_no_part_behind(self):
        """The next parse adds its rows to the set it finds under this hash."""
        document = self.document(
            backend_lock=True, processing_status=PROCESSING, pdf_file_hash="abc"
        )
        for text in ("one", "two", "three"):
            Annotation.objects.create(
                document=document, creator=self.user, raw_text=text, structural=True
            )

        class Killed(BaseException):
            """Nothing in the application handles this, as with a real kill."""

        save = Annotation.save
        saved: list[Annotation] = []

        def killed_on_the_second_row(annotation, *args, **kwargs):
            if saved:
                raise Killed
            saved.append(annotation)
            return save(annotation, *args, **kwargs)

        with mock.patch.object(Annotation, "save", killed_on_the_second_row):
            with self.assertRaises(Killed):
                create_structural_annotation_set(
                    document, self.user, parser_name="parser"
                )

        document.refresh_from_db()
        self.assertIsNone(document.structural_annotation_set_id)
        self.assertFalse(StructuralAnnotationSet.objects.exists())
        self.assertEqual(document.doc_annotations.count(), 3)

    def test_settled_documents_are_left_alone(self):
        self.document("done", backend_lock=False, processing_status=COMPLETED)
        failed = self.document("bad", backend_lock=True, processing_status=FAILED)
        pipeline, finish = self._recover()
        pipeline.assert_not_called()
        finish.assert_not_called()
        self.assertEqual(self._state(failed), (FAILED, True))


class InterruptedJobTests(_RecoveryTestCase):
    def test_jobs_nobody_runs_any_more_are_closed(self):
        now = timezone.now()
        corpus = Corpus.objects.create(
            title="Locked", creator=self.user, backend_lock=True
        )
        fieldset = Fieldset.objects.create(name="F", creator=self.user)
        column = Column.objects.create(
            name="C", fieldset=fieldset, output_type="str", creator=self.user
        )

        def extract(**fields):
            return Extract.objects.create(
                name="E", fieldset=fieldset, corpus=corpus, creator=self.user, **fields
            )

        document = self.document(backend_lock=False, processing_status=COMPLETED)

        def cell(of, **fields):
            return Datacell.objects.create(
                extract=of,
                column=column,
                document=document,
                data_definition="str",
                creator=self.user,
                **fields,
            )

        running, waiting = extract(started=now), extract()
        finished = extract(started=now, finished=now)
        done, unfinished = cell(running, started=now, completed=now), cell(running)
        local = Analyzer.objects.create(
            id="local", task_name="some.task", creator=self.user, manifest={}
        )
        analysis = Analysis.objects.create(
            analyzer=local, creator=self.user, status=JobStatus.RUNNING.value
        )
        export = UserExport.objects.create(creator=self.user, backend_lock=True)

        recovery._fail_interrupted_jobs()

        for row in (
            corpus,
            running,
            waiting,
            finished,
            done,
            unfinished,
            analysis,
            export,
        ):
            row.refresh_from_db()
        self.assertFalse(corpus.backend_lock)
        self.assertIsNotNone(running.finished)
        self.assertEqual(running.error, recovery.INTERRUPTED_ERROR)
        self.assertIsNone(waiting.finished)
        self.assertFalse(finished.error)
        self.assertIsNone(done.failed)
        self.assertIsNotNone(unfinished.failed)
        self.assertEqual(analysis.status, JobStatus.FAILED.value)
        self.assertEqual(analysis.error_message, recovery.INTERRUPTED_ERROR)
        self.assertFalse(export.backend_lock)
        self.assertEqual(export.errors, recovery.INTERRUPTED_ERROR)


class WaitingResearchTests(_RecoveryTestCase):
    def test_only_runs_that_had_not_begun_are_queued_again(self):
        corpus = Corpus.objects.create(title="Leases", creator=self.user)
        waiting, _, _ = (
            ResearchReport.objects.create(
                corpus=corpus, creator=self.user, prompt="?", status=status
            )
            for status in (JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.COMPLETED)
        )
        with mock.patch.object(research_tasks.run_deep_research, "delay") as queued:
            recovery.recover_interrupted_work()
        queued.assert_called_once_with(waiting.pk)


class MissingEmbeddingTests(_RecoveryTestCase):
    EMBEDDER = "opencontractserver.pipeline.embedders.test_embedder.TestEmbedder"

    def setUp(self):
        super().setUp()
        self.corpus = Corpus.objects.create(title="C", creator=self.user)
        self.set = StructuralAnnotationSet.objects.create(
            content_hash="embedding", creator=self.user
        )
        with mock.patch(
            "opencontractserver.documents.signals.calculate_embedding_for_doc_text"
        ):
            self.done = self._document("done", locked=False)
        self.label = AnnotationLabel.objects.create(
            text=OC_SUBTREE_GROUP_LABEL_NAME, creator=self.user
        )

    def _document(self, name, *, locked, structural_set=None) -> Document:
        document = self.document(
            name,
            backend_lock=locked,
            processing_status=PROCESSING if locked else COMPLETED,
            txt_extract_file=f"{name}.txt",
            structural_annotation_set=structural_set or self.set,
        )
        DocumentPath.objects.create(
            document=document,
            corpus=self.corpus,
            creator=self.user,
            path=f"/{name}",
            version_number=1,
        )
        return document

    def _annotation(self, text, structural_set) -> Annotation:
        annotation = Annotation(
            structural_set=structural_set,
            structural=True,
            raw_text=text,
            creator=self.user,
        )
        # bulk_create sends no signals, as for the parser's own annotations.
        return Annotation.objects.bulk_create([annotation])[0]

    def _queued(self) -> dict[str, list]:
        with mock.patch.object(
            recovery, "get_default_embedder_path", return_value=self.EMBEDDER
        ), mock.patch.object(
            recovery, "calculate_embeddings_for_annotation_batch"
        ) as annotations, mock.patch.object(
            recovery, "calculate_embeddings_for_relationship_batch"
        ) as groups, mock.patch.object(
            recovery, "calculate_embedding_for_doc_text"
        ) as documents:
            recovery._queue_missing_embeddings()

        def arguments(task, name):
            return [call.kwargs[name] for call in task.delay.call_args_list]

        return {
            "annotations": arguments(annotations, "annotation_ids"),
            "groups": arguments(groups, "relationship_ids"),
            "documents": arguments(documents, "doc_id"),
        }

    def test_only_what_search_cannot_see_yet_is_embedded(self):
        embedded, missing = (
            self._annotation("embedded", self.set),
            self._annotation("missing", self.set),
        )
        embedded.add_embedding(self.EMBEDDER, [0.1] * 384)
        self._annotation("   ", self.set)  # nothing to embed
        group, other = (
            Relationship.objects.create(
                structural_set=self.set,
                structural=True,
                creator=self.user,
                relationship_label=label,
            )
            for label in (
                self.label,
                AnnotationLabel.objects.create(text="Other", creator=self.user),
            )
        )
        # Unlocking a document queues the embeddings of its annotations.
        still_locked = StructuralAnnotationSet.objects.create(
            content_hash="locked", creator=self.user
        )
        self._document("locked", locked=True, structural_set=still_locked)
        self._annotation("later", still_locked)

        self.assertEqual(
            self._queued(),
            {
                "annotations": [[missing.pk]],
                "groups": [[group.pk]],
                "documents": [self.done.pk],
            },
        )

        missing.add_embedding(self.EMBEDDER, [0.1] * 384)
        group.add_embedding(self.EMBEDDER, [0.1] * 384)
        self.done.add_embedding(self.EMBEDDER, [0.1] * 384)
        self.assertEqual(
            self._queued(), {"annotations": [], "groups": [], "documents": []}
        )

    def test_large_backlogs_are_split_into_batches(self):
        rows = [self._annotation(f"clause {n}", self.set) for n in range(5)]
        with mock.patch.object(recovery, "EMBEDDING_BATCH_SIZE", 2):
            batches = self._queued()["annotations"]
        self.assertEqual([len(batch) for batch in batches], [2, 2, 1])
        self.assertEqual(sum(batches, []), sorted(row.pk for row in rows))

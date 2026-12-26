"""Pick up the work a stopped server left unfinished.

Tasks wait in the server's memory, so quitting (or killing) it loses them. The
standard stack's broker redelivers them; here the database says what was still
to do. ``run_lite`` calls ``recover_interrupted_work`` before it starts the
worker, while nothing else can be running.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator

from celery import chain
from django.db.models import Exists, OuterRef
from django.utils import timezone

from opencontractserver.agents.models import AgentActionResult
from opencontractserver.analyzer.models import Analysis
from opencontractserver.annotations.models import Annotation, Embedding, Relationship
from opencontractserver.constants.annotations import OC_SUBTREE_GROUP_LABEL_NAME
from opencontractserver.constants.document_processing import (
    EMBEDDING_BATCH_SIZE,
    STUCK_DOCUMENT_SWEEP_ERROR_PREFIX,
)
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusActionExecution,
    TemporaryFileHandle,
)
from opencontractserver.documents.models import (
    Document,
    DocumentProcessingStatus,
)
from opencontractserver.extracts.models import Datacell, Extract
from opencontractserver.pipeline.utils import get_default_embedder_path
from opencontractserver.research.models import ResearchReport
from opencontractserver.research.services.research_reports import ResearchReportService
from opencontractserver.shared.QuerySets import is_live
from opencontractserver.tasks.doc_tasks import (
    _mark_document_failed,
    mark_doc_failed_on_chain_error,
    remap_pending_annotations,
    retry_document_processing,
    set_doc_lock_state,
)
from opencontractserver.tasks.embeddings_task import (
    calculate_embedding_for_doc_text,
    calculate_embeddings_for_annotation_batch,
    calculate_embeddings_for_relationship_batch,
)
from opencontractserver.types.enums import JobStatus
from opencontractserver.users.models import UserExport
from opencontractserver.utils.embedding_identity import embeddable_annotations

logger = logging.getLogger(__name__)

INTERRUPTED_ERROR = "The server stopped before this finished. Start it again."

# Starts like the stuck-document sweep's error because it is the same kind of
# verdict: set_doc_lock_state clears it when the document completes after all.
INTERRUPTED_DOCUMENT_ERROR = (
    f"{STUCK_DOCUMENT_SWEEP_ERROR_PREFIX} "
    "(the server stopped while the document was being processed)."
)


def recover_interrupted_work() -> None:
    """Restart what can be restarted; report the rest as failed."""
    _fail_interrupted_jobs()
    _discard_uploaded_archives()
    _resume_documents()
    _queue_waiting_research()
    _queue_missing_embeddings()


def _fail_interrupted_jobs() -> None:
    """Close jobs nobody is running any more, so they can be started again.

    They are not restarted: they may call a paid model, and some have already
    written part of their results.
    """
    now = timezone.now()

    extracts = Extract.objects.filter(started__isnull=False, finished__isnull=True)
    Datacell.objects.filter(
        extract__in=extracts, completed__isnull=True, failed__isnull=True
    ).update(failed=now, stacktrace=INTERRUPTED_ERROR)

    closed = {
        "extracts": extracts.update(finished=now, error=INTERRUPTED_ERROR),
        "analyses": Analysis.objects.filter(
            status__in=(JobStatus.CREATED, JobStatus.QUEUED, JobStatus.RUNNING),
            analyzer__task_name__isnull=False,
        ).update(
            status=JobStatus.FAILED,
            analysis_completed=now,
            error_message=INTERRUPTED_ERROR,
        ),
        "corpus actions": CorpusActionExecution.objects.filter(
            status__in=(
                CorpusActionExecution.Status.QUEUED,
                CorpusActionExecution.Status.RUNNING,
            )
        ).update(
            status=CorpusActionExecution.Status.FAILED,
            completed_at=now,
            error_message=INTERRUPTED_ERROR,
        ),
        "agent actions": AgentActionResult.objects.filter(
            status__in=(
                AgentActionResult.Status.PENDING,
                AgentActionResult.Status.RUNNING,
            )
        ).update(
            status=AgentActionResult.Status.FAILED,
            completed_at=now,
            error_message=INTERRUPTED_ERROR,
        ),
        "exports": UserExport.objects.filter(backend_lock=True).update(
            backend_lock=False, finished=now, errors=INTERRUPTED_ERROR
        ),
        "corpus locks": Corpus.objects.filter(backend_lock=True).update(
            backend_lock=False
        ),
    }
    for kind, count in closed.items():
        if count:
            logger.warning("Closed %s interrupted %s", count, kind)


def _discard_uploaded_archives() -> None:
    """Delete the archives of ZIP and corpus imports that did not end.

    Their tasks are gone and are not queued again, because part of the documents may
    already be there.
    """
    for archive in TemporaryFileHandle.objects.all():
        archive.delete()


def _resume_documents() -> None:
    """Queue every document that was waiting for, or in, the ingest pipeline."""
    interrupted = Document.objects.filter(
        backend_lock=True,
        ingestion_run__isnull=True,  # those have their own ledger and beat task
        processing_status__in=(
            DocumentProcessingStatus.PENDING,
            DocumentProcessingStatus.PROCESSING,
        ),
    )
    for document in interrupted:
        started = document.processing_status == DocumentProcessingStatus.PROCESSING
        if started and document.processing_error == INTERRUPTED_DOCUMENT_ERROR:
            # Stopped twice in the middle of this document. It may be what
            # brings the server down (out of memory), so do not try a third
            # time unasked: with a restart policy that would never end.
            _mark_document_failed(document, INTERRUPTED_DOCUMENT_ERROR)
            continue

        if document.structural_annotation_set_id:
            # Parsed: linking the set is the parser's last step.
            logger.info("Finishing interrupted document %s", document.pk)
            chain(
                remap_pending_annotations.si(doc_id=document.pk),
                set_doc_lock_state.si(locked=False, doc_id=document.pk),
            ).apply_async(
                link_error=mark_doc_failed_on_chain_error.s(doc_id=document.pk)
            )
            continue

        _discard_partial_parse(document)
        _mark_document_failed(
            document, INTERRUPTED_DOCUMENT_ERROR, create_notification=False
        )
        result = retry_document_processing(document.creator_id, document.pk)
        logger.info("Restarting document %s: %s", document.pk, result["message"])
        if started and result["status"] == "queued":
            Document.objects.filter(pk=document.pk).update(
                processing_error=INTERRUPTED_DOCUMENT_ERROR
            )


def _queue_waiting_research() -> None:
    """Queue the research runs that had not begun; their tasks are gone.

    One that had begun is resumed by the periodic ``reap_stalled_research``.
    """
    for report in ResearchReport.objects.filter(status=JobStatus.QUEUED):
        ResearchReportService.resume(report)


def _discard_partial_parse(document: Document) -> None:
    """Drop rows a parse wrote before it was cut off; the next one repeats them."""
    for model in (Relationship, Annotation):
        model.objects.filter(
            document=document, structural=True, structural_set__isnull=True
        ).delete()


def _queue_missing_embeddings() -> None:
    """Embed what was saved but not embedded yet; search cannot see it.

    Covers the default embedder, which global search and every corpus without an
    embedder of its own use.
    """
    path = get_default_embedder_path()
    if not path:
        return

    def without_embedding(queryset, target: str):
        embeddings = Embedding.objects.filter(
            **{target: OuterRef("pk")}, embedder_path=path
        )
        return queryset.filter(~Exists(embeddings)).values_list("pk", flat=True)

    annotations = without_embedding(
        # set_doc_lock_state embeds those of the documents it unlocks.
        embeddable_annotations(Annotation.objects.all()).exclude(
            structural_set__documents__backend_lock=True
        ),
        "annotation_id",
    )
    groups = without_embedding(
        Relationship.objects.filter(
            structural=True, relationship_label__text=OC_SUBTREE_GROUP_LABEL_NAME
        ),
        "relationship_id",
    )
    for ids in _batches(annotations):
        calculate_embeddings_for_annotation_batch.delay(
            annotation_ids=ids, embedder_path=path
        )
    for ids in _batches(groups):
        calculate_embeddings_for_relationship_batch.delay(
            relationship_ids=ids, embedder_path=path
        )

    documents = without_embedding(
        Document.objects.filter(
            is_live("path_records__"),
            backend_lock=False,
            txt_extract_file__gt="",
        ),
        "document_id",
    )
    for doc_id in set(documents):
        calculate_embedding_for_doc_text.delay(doc_id=doc_id, embedder_path=path)


def _batches(ids) -> Iterator[list[int]]:
    unique = sorted(set(ids))
    for start in range(0, len(unique), EMBEDDING_BATCH_SIZE):
        yield unique[start : start + EMBEDDING_BATCH_SIZE]

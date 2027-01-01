import logging
from typing import Any, Optional

from django.contrib.auth import get_user_model
from django.utils import timezone

from config import celery_app
from opencontractserver.analyzer.models import Analysis, GremlinEngine
from opencontractserver.analyzer.services import AnalysisLifecycleService
from opencontractserver.analyzer.utils import get_gremlin_manifests
from opencontractserver.documents.models import DocumentAnalysisRow
from opencontractserver.types.dicts import (
    AnalyzerManifest,
    OpenContractsGeneratedCorpusPythonType,
)
from opencontractserver.types.enums import JobStatus

# Excellent django logging guidance here: https://docs.python.org/3/howto/logging-cookbook.html
from opencontractserver.utils.analyzer import (
    import_annotations_from_analysis,
    install_analyzers,
    run_analysis,
)

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)

User = get_user_model()


@celery_app.task()
def import_analysis(
    creator_id: int | str,
    analysis_id: int | str,
    analysis_results: OpenContractsGeneratedCorpusPythonType,
    callback_token_hash: str = "",
) -> bool:
    """Store what an external analyzer reports. The view has asked whether that is still
    allowed, and this asks again, because it may have waited in a queue.

    ``callback_token_hash`` is that of the token that the view used up. A refusal gives it
    back, so that the analyzer can report again when the rights are back.
    """
    logger.info(f"import_analysis - creator_id: {creator_id}")
    logger.info(f"import_analysis - analysis_id: {analysis_id}")

    refused = AnalysisLifecycleService.refuse_results(analysis_id, storing=True)
    if refused is not None:
        # The view imports this module. It has told the owner that the run is complete.
        from opencontractserver.analyzer.views import _create_analysis_notification

        refused.give_back_callback_token(callback_token_hash)
        _create_analysis_notification(refused, success=False)
        return False
    stored = import_annotations_from_analysis(
        analysis_id=analysis_id,
        creator_id=creator_id,
        analysis_results=analysis_results,
    )
    AnalysisLifecycleService.end_executions(
        int(analysis_id),
        "" if stored else "The results could not be stored. See the import log.",
        reported=True,
    )
    return stored


@celery_app.task()
def start_analysis(
    analysis_id: str,
    doc_ids: Optional[list[int | str]] = None,
) -> bool:
    """Send documents to an external analyzer, if that is still allowed."""
    analysis = Analysis.objects.get(pk=analysis_id)
    if not AnalysisLifecycleService.still_allowed(analysis):
        AnalysisLifecycleService.refuse_run(analysis)
        return False
    if not doc_ids and analysis.analyzed_corpus is not None:
        doc_ids = AnalysisLifecycleService.documents_of_corpus(analysis)
        if not doc_ids:
            mark_analysis_complete(analysis_id)
            return True
    if doc_ids:
        doc_ids = AnalysisLifecycleService.documents_to_run(analysis, doc_ids)
        if not doc_ids:
            AnalysisLifecycleService.refuse_run(
                analysis, AnalysisLifecycleService.DOCUMENTS_REFUSED
            )
            return False

    run_analysis(analysis_id=analysis_id, doc_ids=doc_ids)

    return True


@celery_app.task()
def request_gremlin_manifest(gremlin_id: int) -> list[AnalyzerManifest]:
    logger.info("request_gremlin_manifest() - Start...")

    gremlin = GremlinEngine.objects.get(id=gremlin_id)

    gremlin.install_started = timezone.now()
    gremlin.save(update_fields=["install_started", "modified"])

    analyzer_manifests = get_gremlin_manifests(gremlin_id)
    # logger.info(
    #     f"request_gremlin_manifest() - analyzer_manifests: {analyzer_manifests}"
    # )
    logger.info("request_gremlin_manifest() - End.")

    return analyzer_manifests or []


@celery_app.task()
def install_analyzer_task(
    analyzer_manifests: list[AnalyzerManifest],
    gremlin_id: int,
) -> list[str]:
    # logger.info(f"install_analyzer_task() - analyzer_manifests: {analyzer_manifests}")

    gremlin = GremlinEngine.objects.get(id=gremlin_id)

    install_response = install_analyzers(
        gremlin_id=gremlin_id,
        analyzer_manifests=analyzer_manifests,
    )

    gremlin.install_completed = timezone.now()
    gremlin.save(update_fields=["install_completed", "modified"])

    return install_response


@celery_app.task()
def mark_analysis_complete(analysis_id: str | int, doc_ids: Any = None) -> None:
    """Only callbacks that an earlier version queued send ``doc_ids``.

    That version left it to them to list the documents of the run. Some may have been
    left out of it since, so the ones with results are listed.
    """
    analysis = Analysis.objects.get(pk=analysis_id)
    analysis.analysis_completed = timezone.now()
    if analysis.status != JobStatus.FAILED.value:
        analysis.status = JobStatus.COMPLETED.value
    analysis.save(update_fields=["analysis_completed", "status", "modified"])
    if doc_ids is not None:
        done = DocumentAnalysisRow.objects.filter(analysis=analysis)
        analysis.analyzed_documents.add(*done.values_list("document_id", flat=True))

    # Mark any related CorpusActionExecutions as completed
    # These were set to RUNNING when the analysis was queued
    updated_count = AnalysisLifecycleService.end_executions(analysis)

    if updated_count:
        logger.info(
            f"Analysis {analysis_id} marked complete, "
            f"updated {updated_count} CorpusActionExecution(s)"
        )

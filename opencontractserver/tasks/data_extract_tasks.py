"""Celery orchestration and persistence for Tabula Razer fieldset extraction."""

import json
import logging
import traceback
from typing import Any, Optional

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from oc_extract import engine
from oc_extract.constants import FAILURE_MODE_INVALID_COLUMN
from oc_extract.diagnostics import failure_message
from oc_extract.models import Column as ExtractColumn
from oc_extract.models import ExtractionRecord, ExtractionStatus
from opencontractserver.annotations.models import Annotation
from opencontractserver.constants.extraction import (
    DATACELL_DATA_KEY,
    DEFAULT_EXTRACT_MODEL,
    FAILURE_MODE_PERMISSION_DENIED,
)
from opencontractserver.extracts.models import Column, Datacell
from opencontractserver.extracts.services.cell_document import (
    CellDocument,
    authorized_corpus,
    load_cell_document,
    visible_annotations,
)
from opencontractserver.llms.history_processors import CompactingModel
from opencontractserver.llms.model_factory import abuild_agent_model
from opencontractserver.shared.decorators import celery_task_with_async_to_sync
from opencontractserver.utils.extraction_grounding import persist_grounded_spans
from opencontractserver.utils.vcr_replay import maybe_vcr_cassette

logger = logging.getLogger(__name__)


def _column_spec(column: Column) -> ExtractColumn:
    """The shared extraction core's view of a ``Column`` (prompt + type fields)."""
    return ExtractColumn(
        id=str(column.pk),
        name=column.name,
        query=column.query,
        match_text=column.match_text,
        must_contain_text=column.must_contain_text,
        limit_to_label=column.limit_to_label,
        instructions=column.instructions,
        output_type=column.output_type,
        extract_is_list=column.extract_is_list,
        is_manual_entry=column.is_manual_entry,
        task_name=column.task_name,
        display_order=column.display_order,
    )


async def _aresolve_extract_model(
    model_override: Optional[str], corpus_id: Optional[int]
) -> str:
    """Resolve the model spec a single extraction cell will run on.

    Walks the canonical priority chain so extraction honours a live LLM
    retarget instead of being pinned to a compile-time constant (issue #2078):

        ``model_override`` (operator-only per-call pin)
        → the corpus's ``preferred_llm``
        → the install-wide ``PipelineSettings.default_llm`` (System Settings)
        → ``settings.DEFAULT_LLM``
        → :data:`DEFAULT_EXTRACT_MODEL`

    ``DEFAULT_EXTRACT_MODEL`` stays the *terminal* fallback rather than the
    top of the chain, so a stock install with nothing configured resolves to
    exactly the same model as before, while an install that has expressed a
    preference at any tier now retargets extraction without a worker restart.
    Deliberate asymmetry vs. the general resolver: because the composed
    ``settings_default`` here is always truthy, ``resolve_model_spec``'s own
    legacy ``settings.OPENAI_MODEL`` fallback never engages for extraction —
    matching the pre-#2078 behaviour, which never consulted it either.

    ORM reads (the corpus row and the ``PipelineSettings`` singleton) are
    threaded through ``sync_to_async``; ``resolve_model_spec`` stays ORM-free.
    """
    from django.conf import settings as django_settings

    from opencontractserver.llms.llm_registry import resolve_model_spec
    from opencontractserver.pipeline.utils import get_default_llm_spec

    @sync_to_async
    def _corpus_preferred_llm() -> Optional[str]:
        if not corpus_id:
            return None
        from opencontractserver.corpuses.models import Corpus

        return (
            Corpus.objects.filter(pk=corpus_id)
            .values_list("preferred_llm", flat=True)
            .first()
        )

    settings_default = (
        await sync_to_async(get_default_llm_spec)()
        or getattr(django_settings, "DEFAULT_LLM", "")
        or DEFAULT_EXTRACT_MODEL
    )
    return resolve_model_spec(
        explicit=model_override,
        corpus_preferred=await _corpus_preferred_llm(),
        settings_default=settings_default,
    )


@sync_to_async
@transaction.atomic
def _start_cell(pk: int) -> tuple[Datacell, list[int]]:
    """Begin a fresh attempt; returns the cell and the grounding rows it unlinked."""
    cell = (
        Datacell.objects.select_for_update(of=("self",))
        .select_related("extract", "document", "column", "creator")
        .get(pk=pk)
    )
    cell.started = timezone.now()
    cell.completed = cell.failed = cell.stacktrace = cell.llm_call_log = None
    cell.data = {}
    cell.save(
        update_fields=[
            "started",
            "modified",
            "completed",
            "failed",
            "stacktrace",
            "llm_call_log",
            "data",
        ]
    )
    unlinked = list(
        cell.sources.filter(is_grounding_source=True).values_list("pk", flat=True)
    )
    cell.sources.clear()
    return cell, unlinked


@sync_to_async
def _discard_unlinked_grounding(annotation_ids: list[int]) -> None:
    """Delete grounding rows a retry unlinked once no cell cites them.

    Runs after the new attempt settles, so a re-grounded span reuses its row.
    Rows are shared across cells (``persist_grounded_spans`` uses
    ``get_or_create``), so a row survives while any ``Datacell`` lists it. Best
    effort: a leftover row is clutter, never evidence, because
    ``visible_annotations`` keeps grounding rows out of every cell's index.
    """
    if not annotation_ids:
        return
    try:
        with transaction.atomic():
            Annotation.objects.filter(
                pk__in=annotation_ids,
                is_grounding_source=True,
                referencing_cell__isnull=True,
            ).delete()
    except Exception:
        logger.warning(
            "Could not discard unlinked grounding rows %s",
            annotation_ids,
            exc_info=True,
        )


@sync_to_async
@transaction.atomic
def _save_record(
    cell: Datacell,
    source: CellDocument,
    record: ExtractionRecord,
    config: engine.EngineConfig,
):
    # A later delivery owns the row once it has started a fresh attempt.
    owner = (
        Datacell.objects.select_for_update(of=("self",))
        .select_related("document", "creator", "extract")
        .filter(pk=cell.pk, started=cell.started)
        .first()
    )
    if owner is None:
        return
    if (
        owner.document_id != cell.document_id
        or owner.creator_id != cell.creator_id
        or authorized_corpus(owner) != source.corpus
    ):
        raise PermissionDenied("Document scope changed during extraction.")
    # A run that never reached the model (e.g. an invalid column) has no log.
    cell.llm_call_log = (
        None
        if record.llm_call_log is None
        else json.dumps(record.llm_call_log, indent=2)
    )
    if record.status == ExtractionStatus.COMPLETED:
        cell.data = {DATACELL_DATA_KEY: record.data}
        cell.completed = record.completed_at
        ids = set(record.sources)
        for span in record.grounding:
            ids.update(span.annotation_ids)
        try:
            with transaction.atomic():
                if ids:
                    rows = visible_annotations(owner, source.corpus).filter(pk__in=ids)
                    cell.sources.add(*rows.values_list("pk", flat=True))
        except Exception:
            logger.warning(
                "Could not link citations for cell %s", cell.pk, exc_info=True
            )

        # Offsets in a synthetic index only locate excerpts within that index.
        if (
            source.annotation_type
            and source.corpus
            and not source.context.index.text_is_synthetic
        ):
            try:
                with transaction.atomic():
                    persist_grounded_spans(
                        cell,
                        source.corpus,
                        record.grounding,
                        source.pdf_layer,
                        source.annotation_type,
                    )
            except Exception:
                logger.warning(
                    "Could not persist grounded spans for cell %s",
                    cell.pk,
                    exc_info=True,
                )
    else:
        # The grid represents absent values as failed cells, distinguished by
        # the engine's failure_mode in the stacktrace.
        cell.failed = record.completed_at
        detail = record.error or failure_message(
            record.failure_mode or "", config.request_limit
        )
        logger.warning(
            "Extraction for cell %s ended with failure_mode=%s",
            cell.pk,
            record.failure_mode,
        )
        cell.stacktrace = f"failure_mode={record.failure_mode}\n\n{detail}"
    cell.save(
        update_fields=[
            "data",
            "completed",
            "failed",
            "llm_call_log",
            "stacktrace",
            "modified",
        ]
    )


def _compacting(model: Any, spec: str) -> Any:
    """Wrap the cell's model with the in-run history compaction.

    The engine builds its own ``pydantic_ai.Agent``, so the factory's
    ``ProcessHistory`` capability never reaches it; without this, long
    documents can exceed the context window part-way through a run. A spec
    that cannot be built here is passed through unwrapped so the engine
    reports it as an ordinary ``failure_mode=exception`` cell.
    """
    try:
        return CompactingModel(model, model_name=spec)
    except Exception:
        logger.warning("Cannot build model %s for compaction", spec, exc_info=True)
        return model


async def _fail_cell(cell: Datacell, stacktrace: str) -> None:
    """Mark this delivery's attempt failed; a later delivery owns the row."""
    now = timezone.now()
    await Datacell.objects.filter(pk=cell.pk, started=cell.started).aupdate(
        failed=now, modified=now, stacktrace=stacktrace
    )


@celery_task_with_async_to_sync()
async def doc_extract_query_task(
    cell_id: int,
    similarity_top_k: int = 10,
    max_token_length: int = 64000,
    model_override: str | None = None,
) -> None:
    """Extract one cell. max_token_length remains reserved for caller compatibility."""
    cell, unlinked_grounding = await _start_cell(cell_id)
    try:
        if model_override is not None:
            allowed = getattr(settings, "BENCHMARK_ALLOWED_MODEL_OVERRIDES", None)
            if allowed is not None and model_override not in allowed:
                raise ValueError(
                    f"model_override {model_override!r} is not in BENCHMARK_ALLOWED_MODEL_OVERRIDES"
                )
            if allowed is None:
                logger.warning(
                    "BENCHMARK_ALLOWED_MODEL_OVERRIDES unset; accepting model_override=%r for cell %s",
                    model_override,
                    cell_id,
                )

        source = await sync_to_async(load_cell_document)(cell)
        spec = await _aresolve_extract_model(
            model_override, source.corpus.pk if source.corpus else None
        )
        config = engine.EngineConfig(
            model=_compacting(await abuild_agent_model(spec), spec),
            similarity_top_k=similarity_top_k,
            include_llm_log=True,
        )
        with maybe_vcr_cassette():
            record = await engine.extract_column(
                source.context,
                _column_spec(cell.column),
                fieldset_id=str(cell.column.fieldset_id),
                config=config,
            )
        if source.denied is not None:
            raise PermissionDenied(source.denied)
        await _save_record(cell, source, record, config)
    except PermissionDenied as exc:
        # An out-of-scope document is a settled outcome, like a model-run
        # failure: raising would fail the chord header and leave the extract
        # unfinished forever.
        await _fail_cell(
            cell, f"failure_mode={FAILURE_MODE_PERMISSION_DENIED}\n\n{exc}"
        )
        logger.warning("Extraction denied for cell %s: %s", cell_id, exc)
        return
    except Exception:
        await _fail_cell(cell, traceback.format_exc())
        logger.exception("Extraction failed for cell %s", cell_id)
        raise
    finally:
        await _discard_unlinked_grounding(unlinked_grounding)
    # A malformed column historically raises at the task boundary. Model-run
    # failures settle the cell so the extract's Celery chord can finish.
    if record.failure_mode == FAILURE_MODE_INVALID_COLUMN:
        raise ValueError(record.error)

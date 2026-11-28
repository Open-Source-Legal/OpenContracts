"""Run a fieldset over a set of documents and write one JSONL per column.

The standalone counterpart of the server's ``run_extract`` orchestrator:
it fans the fieldset's columns out over the selected documents, but loads
each document's text and annotation hierarchy once and shares it across
that document's columns, and writes results to disk instead of Datacells.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic_ai.models import infer_model

from oc_extract import __version__
from oc_extract.constants import (
    DEFAULT_CONCURRENCY,
    DEFAULT_EXTRACT_TASK_NAME,
    FAILURE_MODE_DOCUMENT_LOAD,
    FAILURE_MODE_EXCEPTION,
    MANIFEST_FILENAME,
    RECORD_SCHEMA_VERSION,
)
from oc_extract.engine import (
    DocumentContext,
    EngineConfig,
    extract_column,
    failed_record,
)
from oc_extract.llm import model_label, resolve_model
from oc_extract.models import Column, Document, ExtractionRecord, Fieldset, SkipReason
from oc_extract.sources.base import DocumentSelection, DocumentSource
from oc_extract.writer import JsonlWriters

logger = logging.getLogger(__name__)

RecordCallback = Callable[[ExtractionRecord], None]


class ConfigurationError(ValueError):
    """The run cannot start (bad model spec, mismatched resume directory...)."""


@dataclass(frozen=True)
class ColumnOutput:
    column: Column
    path: Path
    counts: dict[str, int]


@dataclass(frozen=True)
class RunResult:
    fieldset: Fieldset
    output_dir: Path
    manifest_path: Path
    document_count: int
    columns: list[ColumnOutput] = field(default_factory=list)
    skipped_columns: list[tuple[Column, SkipReason]] = field(default_factory=list)

    @property
    def files(self) -> list[Path]:
        """The JSONL files, one per extracted column, in fieldset order."""
        return [output.path for output in self.columns]

    @property
    def failed_count(self) -> int:
        return sum(output.counts.get("failed", 0) for output in self.columns)


def plan_columns(
    fieldset: Fieldset,
) -> tuple[list[Column], list[tuple[Column, SkipReason]]]:
    """Split a fieldset into columns this package runs and ones it skips."""
    runnable: list[Column] = []
    skipped: list[tuple[Column, SkipReason]] = []
    for column in fieldset.columns:
        if column.is_manual_entry:
            skipped.append((column, SkipReason.MANUAL_ENTRY))
        elif column.task_name != DEFAULT_EXTRACT_TASK_NAME:
            skipped.append((column, SkipReason.CUSTOM_TASK))
        elif not (column.query or column.match_text):
            skipped.append((column, SkipReason.NO_PROMPT))
        else:
            runnable.append(column)
    return runnable, skipped


def _prepare_model(config: EngineConfig) -> EngineConfig:
    """Build the model once, so a bad spec or missing key fails before work."""
    try:
        model = infer_model(resolve_model(config.model))
    except Exception as exc:  # noqa: BLE001 - provider SDKs raise assorted types
        raise ConfigurationError(f"Cannot use model {config.model!r}: {exc}") from exc
    return replace(config, model=model)


def _check_resume_target(manifest_path: Path, fieldset: Fieldset) -> None:
    if not manifest_path.exists():
        return
    try:
        previous = json.loads(manifest_path.read_text(encoding="utf-8"))
        previous_id = previous["fieldset"]["id"]
    except (OSError, ValueError, KeyError, TypeError):
        return
    if previous_id != fieldset.id:
        raise ConfigurationError(
            f"{manifest_path.parent} holds results for fieldset {previous_id}, "
            f"not {fieldset.id}; choose another output directory."
        )


def _write_manifest(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    tmp.replace(path)


async def run_extraction(
    source: DocumentSource,
    *,
    output_dir: str | Path,
    fieldset_id: str | None = None,
    selection: DocumentSelection | None = None,
    extract_id: str | None = None,
    config: EngineConfig = EngineConfig(),
    concurrency: int = DEFAULT_CONCURRENCY,
    resume: bool = False,
    on_record: RecordCallback | None = None,
) -> RunResult:
    """Extract every runnable column of a fieldset from every selected document.

    Select documents with ``selection`` (a corpus and/or document ids) or
    ``extract_id`` (an existing server extract, which also supplies the
    fieldset unless ``fieldset_id`` overrides it).
    """
    if (selection is None) == (extract_id is None):
        raise ConfigurationError("Pass exactly one of selection or extract_id.")
    if concurrency < 1:
        raise ConfigurationError("concurrency must be at least 1.")
    output_path = Path(output_dir)
    started_at = datetime.now(timezone.utc)

    documents: Sequence[Document]
    if extract_id is not None:
        target = await source.get_extract(extract_id)
        fieldset_id = fieldset_id or target.fieldset_id
        corpus_id = target.corpus_id
        documents = target.documents
    else:
        assert selection is not None
        corpus_id = selection.corpus_id
        documents = await source.list_documents(selection)
    if not fieldset_id:
        raise ConfigurationError("A fieldset id is required.")

    fieldset = await source.get_fieldset(fieldset_id)
    runnable, skipped = plan_columns(fieldset)
    for column, reason in skipped:
        logger.warning("Skipping column %r (%s)", column.name, reason.value)

    manifest_path = output_path / MANIFEST_FILENAME
    if resume:
        _check_resume_target(manifest_path, fieldset)
    if runnable and documents:
        config = _prepare_model(config)

    writers = JsonlWriters(output_path, runnable, resume=resume)
    documents_sem = asyncio.Semaphore(concurrency)
    cells_sem = asyncio.Semaphore(concurrency)

    def emit(record: ExtractionRecord) -> None:
        writers.write(record)
        if on_record is not None:
            on_record(record)

    async def run_cell(context: DocumentContext, column: Column) -> None:
        async with cells_sem:
            try:
                record = await extract_column(
                    context, column, fieldset_id=fieldset.id, config=config
                )
            except Exception as exc:  # noqa: BLE001 - keep the run going
                logger.exception("Unexpected error extracting %r", column.name)
                record = failed_record(
                    fieldset_id=fieldset.id,
                    column=column,
                    document=context.document,
                    failure_mode=FAILURE_MODE_EXCEPTION,
                    error=f"{type(exc).__name__}: {exc}",
                    model=config.model,
                )
        emit(record)

    async def run_document(document: Document) -> None:
        pending = [c for c in runnable if not writers.is_settled(c.id, document.id)]
        if not pending:
            return
        async with documents_sem:
            try:
                context = await DocumentContext.load(
                    source,
                    document,
                    corpus_id,
                    semantic_search=config.semantic_search,
                )
            except Exception as exc:  # noqa: BLE001 - recorded per cell
                logger.error("Could not load document %s: %s", document.id, exc)
                for column in pending:
                    emit(
                        failed_record(
                            fieldset_id=fieldset.id,
                            column=column,
                            document=document,
                            failure_mode=FAILURE_MODE_DOCUMENT_LOAD,
                            error=f"{type(exc).__name__}: {exc}",
                            model=config.model,
                        )
                    )
                return
            await asyncio.gather(*(run_cell(context, c) for c in pending))

    try:
        await asyncio.gather(*(run_document(d) for d in documents))
    finally:
        writers.close()

    columns = [
        ColumnOutput(
            column=column,
            path=writers.paths[column.id],
            counts=dict(writers.counts[column.id]),
        )
        for column in runnable
    ]
    _write_manifest(
        manifest_path,
        {
            "schema_version": RECORD_SCHEMA_VERSION,
            "tool": {"name": "opencontracts-extract", "version": __version__},
            "fieldset": {"id": fieldset.id, "name": fieldset.name},
            "extract_id": extract_id,
            "corpus_id": corpus_id,
            "document_count": len(documents),
            "model": model_label(config.model),
            "config": {
                "temperature": config.temperature,
                "max_tokens": config.max_tokens,
                "request_limit": config.request_limit,
                "output_retries": config.output_retries,
                "similarity_top_k": config.similarity_top_k,
                "full_text_char_limit": config.full_text_char_limit,
                "semantic_search": config.semantic_search,
                "ground_results": config.ground_results,
            },
            "started_at": started_at.isoformat(),
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "columns": [
                {
                    "id": output.column.id,
                    "name": output.column.name,
                    "file": output.path.name,
                    "output_type": output.column.output_type,
                    "extract_is_list": output.column.extract_is_list,
                    "counts": output.counts,
                }
                for output in columns
            ],
            "skipped_columns": [
                {"id": column.id, "name": column.name, "reason": reason.value}
                for column, reason in skipped
            ],
        },
    )
    return RunResult(
        fieldset=fieldset,
        output_dir=output_path,
        manifest_path=manifest_path,
        document_count=len(documents),
        columns=columns,
        skipped_columns=skipped,
    )

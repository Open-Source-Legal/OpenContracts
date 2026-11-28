"""Extract one column from one document with a pydantic-ai agent.

This is the standalone counterpart of the server's ``doc_extract_query_task``:
same prompt assembly, model temperature rules, request budget, output
retries and failure-mode vocabulary. What differs is the substrate — the
agent's tools read a :class:`~oc_extract.index.DocumentIndex` built from an
API instead of the server's ORM and vector store — and the result, which is
an :class:`~oc_extract.models.ExtractionRecord` rather than a ``Datacell``.

The structured output is a forced ``final_result`` tool whose argument is
``Optional[<column type>]``: the agent can always commit to an explicit
null, so "not in this document" is a first-class answer rather than an
ambiguous ``None``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional, cast

from pydantic_ai import Agent, AgentRetries, ToolOutput, capture_run_messages
from pydantic_ai.exceptions import UnexpectedModelBehavior, UsageLimitExceeded
from pydantic_ai.messages import ModelMessage, ModelMessagesTypeAdapter
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import UsageLimits

from oc_extract.constants import (
    DEFAULT_EXTRACT_MODEL,
    DEFAULT_SIMILARITY_TOP_K,
    EXTRACT_AGENT_REQUEST_LIMIT,
    EXTRACT_FULL_TEXT_CHAR_LIMIT,
    FAILURE_MODE_EXCEPTION,
    FAILURE_MODE_INVALID_COLUMN,
    NONE_RESULT_AGENT_COMMITTED,
    NONE_RESULT_INVALID_OUTPUT,
    NONE_RESULT_USAGE_LIMIT,
    OUTPUT_TOOL_NAME,
    STRUCTURED_OUTPUT_RETRIES,
)
from oc_extract.diagnostics import (
    classify_none_result,
    failure_message,
    usage_from_messages,
)
from oc_extract.grounding import ground_value
from oc_extract.index import DocumentIndex
from oc_extract.llm import ModelSpec, model_label, resolve_model, resolve_temperature
from oc_extract.models import (
    Column,
    Document,
    ExtractionRecord,
    ExtractionStatus,
    GroundedSpan,
)
from oc_extract.output_types import resolve_target_type, to_jsonable
from oc_extract.prompts import build_extraction_prompt, build_system_prompt
from oc_extract.sources.base import DocumentSource
from oc_extract.tools import ExtractionDeps, SemanticSearchFn, build_tools

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EngineConfig:
    """Run-wide extraction settings."""

    model: ModelSpec = DEFAULT_EXTRACT_MODEL
    #: ``None`` = 0 for Anthropic models, the package default otherwise.
    temperature: float | None = None
    max_tokens: int | None = None
    request_limit: int = EXTRACT_AGENT_REQUEST_LIMIT
    output_retries: int = STRUCTURED_OUTPUT_RETRIES
    similarity_top_k: int = DEFAULT_SIMILARITY_TOP_K
    full_text_char_limit: int = EXTRACT_FULL_TEXT_CHAR_LIMIT
    semantic_search: bool = True
    ground_results: bool = True
    include_llm_log: bool = False


@dataclass
class DocumentContext:
    """Everything the agent may read for one document, loaded once."""

    document: Document
    index: DocumentIndex
    semantic_search: SemanticSearchFn | None = None

    @classmethod
    async def load(
        cls,
        source: DocumentSource,
        document: Document,
        corpus_id: str | None,
        *,
        semantic_search: bool = True,
    ) -> DocumentContext:
        text, annotations = await asyncio.gather(
            source.get_document_text(document),
            source.get_annotations(document, corpus_id),
        )
        # Locating thousands of annotations in a long text is CPU-bound.
        index = await asyncio.to_thread(DocumentIndex, document, annotations, text)

        async def search(query: str, limit: int) -> list[tuple[str, float]]:
            return await source.semantic_search(
                document, query, corpus_id=corpus_id, limit=limit
            )

        enabled = semantic_search and source.supports_semantic_search
        return cls(
            document=document,
            index=index,
            semantic_search=search if enabled else None,
        )


def _now() -> datetime:
    return datetime.now(timezone.utc)


def failed_record(
    *,
    fieldset_id: str,
    column: Column,
    document: Document,
    failure_mode: str,
    error: str,
    model: ModelSpec,
    started_at: datetime | None = None,
    **extra: Any,
) -> ExtractionRecord:
    """A ``failed`` record for a cell that could not be extracted."""
    return ExtractionRecord(
        fieldset_id=fieldset_id,
        column_id=column.id,
        column_name=column.name,
        document_id=document.id,
        document_title=document.title,
        status=ExtractionStatus.FAILED,
        output_type=column.output_type,
        extract_is_list=column.extract_is_list,
        failure_mode=failure_mode,
        error=error,
        model=model_label(model),
        started_at=started_at or _now(),
        completed_at=_now(),
        **extra,
    )


def _llm_log(messages: list[ModelMessage]) -> list[Any]:
    log: list[Any] = json.loads(ModelMessagesTypeAdapter.dump_json(messages))
    return log


async def extract_column(
    context: DocumentContext,
    column: Column,
    *,
    fieldset_id: str,
    config: EngineConfig = EngineConfig(),
) -> ExtractionRecord:
    """Extract ``column`` from ``context.document``; never raises for a cell."""
    started_at = _now()
    model = resolve_model(config.model)
    document = context.document

    try:
        target = resolve_target_type(column)
        prompt = build_extraction_prompt(
            column,
            context.index.text,
            full_text_char_limit=config.full_text_char_limit,
        )
    except ValueError as exc:
        return failed_record(
            fieldset_id=fieldset_id,
            column=column,
            document=document,
            failure_mode=FAILURE_MODE_INVALID_COLUMN,
            error=str(exc),
            model=model,
            started_at=started_at,
        )

    semantic = context.semantic_search if config.semantic_search else None
    deps = ExtractionDeps(
        index=context.index,
        semantic_search=semantic,
        similarity_top_k=config.similarity_top_k,
    )
    settings: ModelSettings = {
        "temperature": resolve_temperature(model, config.temperature)
    }
    if config.max_tokens is not None:
        settings["max_tokens"] = config.max_tokens

    messages: list[ModelMessage] = []
    output: Any = None
    run_failure: str | None = None
    try:
        agent = Agent(
            model,
            instructions=build_system_prompt(document, semantic_search=bool(semantic)),
            # ``target`` is built at runtime, so its static type is unknown.
            output_type=ToolOutput(cast(Any, Optional[target]), name=OUTPUT_TOOL_NAME),
            deps_type=ExtractionDeps,
            tools=build_tools(semantic_search=bool(semantic)),
            model_settings=settings,
            retries=AgentRetries(output=config.output_retries),
        )
        with capture_run_messages() as messages:
            result = await agent.run(
                prompt.text,
                deps=deps,
                usage_limits=UsageLimits(request_limit=config.request_limit),
            )
        output = result.output
    except UsageLimitExceeded as exc:
        logger.warning(
            "Request budget hit for %s / %s: %s", document.id, column.name, exc
        )
        run_failure = NONE_RESULT_USAGE_LIMIT
    except UnexpectedModelBehavior as exc:
        logger.warning("Agent gave up on %s / %s: %s", document.id, column.name, exc)
        run_failure = classify_none_result(messages, config.request_limit)
        if run_failure == NONE_RESULT_AGENT_COMMITTED:
            # It did call the result tool — but never with a valid value.
            run_failure = NONE_RESULT_INVALID_OUTPUT
    except Exception as exc:  # noqa: BLE001 - one bad cell must not stop a run
        logger.exception("Extraction failed for %s / %s", document.id, column.name)
        return failed_record(
            fieldset_id=fieldset_id,
            column=column,
            document=document,
            failure_mode=FAILURE_MODE_EXCEPTION,
            error=f"{type(exc).__name__}: {exc}",
            model=model,
            started_at=started_at,
            sources=deps.cited_annotation_ids,
            usage=usage_from_messages(messages),
            llm_call_log=_llm_log(messages) if config.include_llm_log else None,
        )

    common: dict[str, Any] = dict(
        fieldset_id=fieldset_id,
        column_id=column.id,
        column_name=column.name,
        document_id=document.id,
        document_title=document.title,
        output_type=column.output_type,
        extract_is_list=column.extract_is_list,
        sources=deps.cited_annotation_ids,
        model=model_label(model),
        usage=usage_from_messages(messages),
        started_at=started_at,
        llm_call_log=_llm_log(messages) if config.include_llm_log else None,
    )

    if run_failure is not None:
        return ExtractionRecord(
            **common,
            status=ExtractionStatus.FAILED,
            failure_mode=run_failure,
            error=failure_message(run_failure, config.request_limit),
            completed_at=_now(),
        )
    if output is None:
        return ExtractionRecord(
            **common,
            status=ExtractionStatus.NOT_FOUND,
            failure_mode=NONE_RESULT_AGENT_COMMITTED,
            completed_at=_now(),
        )

    data = to_jsonable(output, target)
    grounding: list[GroundedSpan] = []
    if config.ground_results:
        try:
            grounding = await asyncio.to_thread(ground_value, data, context.index)
        except Exception:  # noqa: BLE001 - grounding is best-effort
            logger.warning(
                "Grounding failed for %s / %s", document.id, column.name, exc_info=True
            )
    return ExtractionRecord(
        **common,
        status=ExtractionStatus.COMPLETED,
        data=data,
        grounding=grounding,
        completed_at=_now(),
    )

"""Agent tools for triggering Extracts and Analyses on a corpus.

These tools let an LLM agent discover the Fieldsets and Analyzers visible
to the calling user and dispatch them just like a human would — without
inventing schemas or analyzers from scratch.

Permissioning is that of the GraphQL surface:

* Discovery tools (``list_*``) are read-only and filter via the model
  manager's ``visible_to_user`` (auth-aware; respects ``is_public``).
* Run tools (``start_extract`` / ``start_analysis``) are approval-gated and go through
  ``ExtractService`` and ``AnalysisLifecycleService``, as the mutations do. So they take
  the same rights, and queue the same jobs.

Document scoping convention (start_extract / start_analysis):

* If the LLM omits ``document_ids``:
    - Corpus-agent context (``document_id`` injected as ``None``):
      defaults to the full visible corpus document set.
    - Document-agent context (``document_id`` injected from agent
      deps): defaults to ``[document_id]`` — single-doc scope.
* Any ``document_ids`` the LLM passes are intersected with the corpus's
  active document set so the agent can never reach documents outside
  the corpus it's working in. A document that is named takes READ of its own, as in the
  mutations.

Parameter naming matches ``build_inject_params_for_context`` in
``opencontractserver.llms.tools.tool_factory`` — ``corpus_id``,
``user_id``, ``document_id``, ``corpus_action_id`` and ``run_scope`` are
auto-injected by the tool wrapper and hidden from the LLM's schema.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from django.db.models import Count, Prefetch, Q

from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.analyzer.services import AnalysisLifecycleService
from opencontractserver.constants.tools import (
    ANALYZER_INPUT_SCHEMA_MAX_INLINE_CHARS,
)
from opencontractserver.constants.tools import (
    EXTRACT_ANALYZER_TOOL_DEFAULT_LIST_LIMIT as DEFAULT_LIST_LIMIT,
)
from opencontractserver.constants.tools import (
    EXTRACT_ANALYZER_TOOL_DEFAULT_RECENT_LIMIT as DEFAULT_RECENT_LIMIT,
)
from opencontractserver.constants.tools import (
    EXTRACT_ANALYZER_TOOL_MAX_LIST_LIMIT as MAX_LIST_LIMIT,
)
from opencontractserver.constants.tools import (
    EXTRACT_STATUS_COMPLETED,
    EXTRACT_STATUS_FAILED,
    EXTRACT_STATUS_QUEUED,
    EXTRACT_STATUS_RUNNING,
)
from opencontractserver.corpuses.models import Corpus, CorpusAction
from opencontractserver.corpuses.services import CorpusDocumentService
from opencontractserver.documents.models import Document
from opencontractserver.extracts.models import Column, Extract, Fieldset
from opencontractserver.extracts.services import ExtractService
from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization.corpus_actions import RunScope
from opencontractserver.types.enums import JobStatus

from ._helpers import _db_sync_to_async, clamp_limit, get_user_or_none

logger = logging.getLogger(__name__)


def _require_user(user_id: int | None, tool_name: str) -> Any:
    if user_id is None:
        raise PermissionError(f"{tool_name} requires an authenticated user.")
    user = get_user_or_none(user_id)
    if user is None:
        raise PermissionError(f"User {user_id} not found.")
    return user


def _clamp_limit(limit: int | None, default: int) -> int:
    """Clamp ``limit`` to ``[1, MAX_LIST_LIMIT]`` (see ``clamp_limit``)."""
    return clamp_limit(limit, default, MAX_LIST_LIMIT)


def _resolve_target_document_ids(
    user: Any,
    corpus: Corpus,
    *,
    requested_ids: list[int] | None,
    agent_document_id: int | None,
) -> list[int]:
    """Resolve which document IDs an extract/analysis run should target.

    Intersects with the corpus's active document set in SQL so the agent
    can never escape the corpus scope it was created in. Documents that are named, and
    the one of a document agent, take READ of their own. Without either it is the whole
    corpus, as far as ``user`` can read that.
    """
    # The caller has checked the corpus. A wall around one of its documents still counts.
    named = CorpusDocumentService.get_corpus_documents_visible_to_user(user, corpus)

    if requested_ids:
        asked_for = {int(d) for d in requested_ids}
        return sorted(named.filter(pk__in=asked_for).values_list("id", flat=True))

    if agent_document_id is not None:
        agent_doc_pk = int(agent_document_id)
        if named.filter(pk=agent_doc_pk).exists():
            return [agent_doc_pk]
        # Silent fallback to full corpus is dangerous: a document agent
        # wired to one doc would quietly become a corpus-wide dispatch.
        # Fail loudly so the LLM can surface the mismatch instead of
        # over-scoping (and over-billing).
        raise ValueError(
            f"Document {agent_document_id} is not part of corpus {corpus.id}; "
            "pass document_ids explicitly or omit them to use the full "
            "corpus scope."
        )
    everything = CorpusDocumentService.get_corpus_documents(user, corpus)
    return sorted(everything.values_list("id", flat=True))


def _extract_status(extract: Extract) -> str:
    if extract.error:
        return EXTRACT_STATUS_FAILED
    if extract.finished:
        return EXTRACT_STATUS_COMPLETED
    if extract.started:
        return EXTRACT_STATUS_RUNNING
    return EXTRACT_STATUS_QUEUED


def _normalize_analysis_status(raw_status: str | None) -> str:
    """Normalise ``Analysis.status`` for the agent surface.

    Pre-fix, ``start_analysis`` returned ``"queued"`` (the Extract
    constant) while ``list_recent_analyses`` passed the raw model value
    (``JobStatus.QUEUED.value`` → ``"QUEUED"``). An LLM that
    polled the listing after dispatching saw the status apparently
    change without anything having happened.

    Resolution: agents always see lowercase status strings, mirroring
    the extract vocabulary (``queued`` / ``running`` / ``completed`` /
    ``failed``). The model still stores uppercase values via
    ``JobStatus`` — only the agent surface is normalised.

    ``raw_status`` is permissive: ``None`` and unknown values pass
    through (lower-cased if string) rather than raising, so a future
    addition to ``JobStatus`` does not crash the listing tool.
    """

    if raw_status is None:
        return ""
    return str(raw_status).lower()


# Default initial status agents see immediately after ``start_analysis``.
# Sourced from ``JobStatus.QUEUED`` and normalised so the value matches
# what ``list_recent_analyses`` would emit on a subsequent poll, closing
# the vocabulary mismatch flagged in PR review.
_ANALYSIS_STATUS_QUEUED = _normalize_analysis_status(JobStatus.QUEUED.value)


def _summarise_input_schema(schema: Any) -> Any:
    """Truncate over-large ``Analyzer.input_schema`` payloads for listing.

    Analyzer authors can register arbitrarily large schemas in their
    decorator. Returning them verbatim from ``list_analyzers``
    inflates the LLM context window on every discovery call. When the
    JSON-serialised schema exceeds
    :data:`ANALYZER_INPUT_SCHEMA_MAX_INLINE_CHARS`, replace it with a
    placeholder pointer; ``start_analysis`` itself does not need the
    schema (the task validates the payload), and the agent can still
    discover the analyzer.
    """

    if schema is None:
        return None
    try:
        serialized = json.dumps(schema)
    except (TypeError, ValueError):
        # Non-serialisable schema is itself a bug, but don't break the
        # listing — surface a placeholder instead.
        return {
            "_truncated": True,
            "_reason": "input_schema is not JSON-serialisable",
        }
    if len(serialized) <= ANALYZER_INPUT_SCHEMA_MAX_INLINE_CHARS:
        return schema
    return {
        "_truncated": True,
        "_reason": (
            "input_schema exceeds "
            f"{ANALYZER_INPUT_SCHEMA_MAX_INLINE_CHARS} chars; call "
            "start_analysis with the analyzer_id to dispatch and let "
            "the task validate the payload server-side."
        ),
        "_size_chars": len(serialized),
    }


def _resolve_corpus_action(
    corpus_action_id: int | None,
    *,
    corpus_id: int,
    tool_name: str,
) -> CorpusAction | None:
    """Resolve a ``corpus_action_id`` while pinning it to ``corpus_id``.

    The parameter is normally framework-injected, but a direct caller of
    ``start_extract`` / ``start_analysis`` could pass any ID. Restricting
    the lookup to the action's parent corpus prevents cross-corpus
    lineage attribution.
    """
    if corpus_action_id is None:
        return None
    try:
        return CorpusAction.objects.get(pk=corpus_action_id, corpus_id=corpus_id)
    except CorpusAction.DoesNotExist:
        logger.warning(
            "%s called with corpus_action_id=%s not attached to corpus %s; "
            "proceeding without lineage link.",
            tool_name,
            corpus_action_id,
            corpus_id,
        )
        return None


def list_fieldsets(
    *,
    corpus_id: int,
    user_id: int | None = None,
    limit: int | None = None,
    include_columns: bool = False,
) -> list[dict[str, Any]]:
    """List Fieldsets visible to the user that can be applied to this corpus.

    By default returns one row per fieldset with just the name, description,
    and a list of column names — enough for the agent to decide which
    fieldset to dispatch. Pass ``include_columns=True`` to get the full
    column definitions (``query``, ``match_text``, ``output_type``,
    ``instructions``) inline; useful when the agent wants to verify a
    fieldset's schema before calling ``start_extract``. Fieldsets pinned as
    the metadata schema of another corpus (via ``Fieldset.corpus``) are
    excluded; fieldsets pinned to *this* corpus are included so the agent
    sees the same set ``start_extract`` accepts.
    """

    user = get_user_or_none(user_id)
    # IDOR: same message whether the corpus is missing or hidden.
    if not BaseService.is_readable(Corpus, corpus_id, user):
        raise ValueError(f"Corpus with id={corpus_id} does not exist.")

    capped_limit = _clamp_limit(limit, DEFAULT_LIST_LIMIT)

    queryset = (
        BaseService.filter_visible(Fieldset, user)
        .filter(Q(corpus__isnull=True) | Q(corpus_id=corpus_id))
        .prefetch_related(
            Prefetch(
                "columns",
                queryset=Column.objects.filter(is_manual_entry=False),
                to_attr="auto_columns",
            )
        )
        # ``-created`` matches ``list_recent_extracts`` so the agent
        # sees a stable, time-ordered list across the two discovery
        # tools. Pre-fix this used ``-modified``, which silently
        # reshuffled positions whenever a fieldset was edited.
        .order_by("-created")[:capped_limit]
    )

    results: list[dict[str, Any]] = []
    for fieldset in queryset:
        auto_columns = list(fieldset.auto_columns)
        # Default to a slim summary so a corpus admin with 20 fieldsets
        # of 10 long-form columns each doesn't return a multi-page
        # payload on every discovery call. ``column_names`` keeps the
        # LLM able to decide which fieldset matches its intent.
        row: dict[str, Any] = {
            "id": fieldset.id,
            "name": fieldset.name,
            "description": fieldset.description,
            "column_count": len(auto_columns),
            # ``extractable=False`` signals the LLM that
            # ``start_extract`` will reject this fieldset (no
            # auto-extract columns — every column is manual-entry,
            # the fieldset is empty, etc.). Surfacing the flag in
            # the listing avoids the LLM optimistically dispatching
            # and discovering the constraint via a ``ValueError``.
            "extractable": len(auto_columns) > 0,
        }
        if include_columns:
            row["columns"] = [
                {
                    "id": column.id,
                    "name": column.name,
                    "query": column.query,
                    "match_text": column.match_text,
                    "output_type": column.output_type,
                    "instructions": column.instructions,
                    "extract_is_list": column.extract_is_list,
                }
                for column in auto_columns
            ]
        else:
            row["column_names"] = [column.name for column in auto_columns]
        results.append(row)

    return results


async def alist_fieldsets(
    *,
    corpus_id: int,
    user_id: int | None = None,
    limit: int | None = None,
    include_columns: bool = False,
) -> list[dict[str, Any]]:
    """Async variant of :func:`list_fieldsets`."""
    return await _db_sync_to_async(list_fieldsets)(
        corpus_id=corpus_id,
        user_id=user_id,
        limit=limit,
        include_columns=include_columns,
    )


def start_extract(
    *,
    corpus_id: int,
    fieldset_id: int,
    user_id: int,
    name: str | None = None,
    document_ids: list[int] | None = None,
    corpus_action_id: int | None = None,
    document_id: int | None = None,
) -> dict[str, Any]:
    """Create a new Extract of the caller in this corpus, and run it.

    ``ExtractService`` decides about the corpus, the fieldset and the documents. Which
    documents are meant is up to ``_resolve_target_document_ids``, which keeps an agent of
    one document to that.
    """
    user = _require_user(user_id, "start_extract")
    corpus = ExtractService.corpus_to_run_in(user, corpus_id)
    if corpus is None:
        raise PermissionError(f"User {user_id} cannot run extracts on {corpus_id}.")
    fieldset = ExtractService.schema_for(user, fieldset_id, corpus)
    if fieldset is None:
        raise PermissionError(
            f"User {user_id} cannot use fieldset {fieldset_id} on corpus {corpus_id}."
        )
    if not fieldset.columns.filter(is_manual_entry=False).exists():
        raise ValueError(
            f"Fieldset {fieldset_id} has no extractable columns "
            "(empty or all manual-entry)."
        )

    corpus_action = _resolve_corpus_action(
        corpus_action_id, corpus_id=corpus_id, tool_name="start_extract"
    )
    # Extraction returns document text, so it takes READ on each document itself.
    target_ids = sorted(
        ExtractService.filter_documents_in_scope(
            user,
            corpus,
            Document.objects.filter(
                pk__in=_resolve_target_document_ids(
                    user,
                    corpus,
                    requested_ids=document_ids,
                    agent_document_id=document_id,
                )
            ),
        ).values_list("pk", flat=True)
    )
    if not target_ids:
        raise ValueError(
            f"No documents available to extract on corpus {corpus_id} "
            "(after permission and scope filtering)."
        )

    extract = ExtractService.create(
        user,
        name=name or f"Agent extract: {fieldset.name} on {corpus.title or 'corpus'}",
        corpus=corpus,
        fieldset=fieldset,
        document_ids=target_ids,
        corpus_action=corpus_action,
        start=True,
    )

    return {
        "extract_id": extract.id,
        "name": extract.name,
        "fieldset_id": fieldset.id,
        "fieldset_name": fieldset.name,
        "document_count": extract.documents.count(),
        "corpus_action_id": corpus_action.id if corpus_action else None,
        "status": EXTRACT_STATUS_QUEUED,
    }


async def astart_extract(
    *,
    corpus_id: int,
    fieldset_id: int,
    user_id: int,
    name: str | None = None,
    document_ids: list[int] | None = None,
    corpus_action_id: int | None = None,
    document_id: int | None = None,
) -> dict[str, Any]:
    """Async variant of :func:`start_extract`."""
    return await _db_sync_to_async(start_extract)(
        corpus_id=corpus_id,
        fieldset_id=fieldset_id,
        user_id=user_id,
        name=name,
        document_ids=document_ids,
        corpus_action_id=corpus_action_id,
        document_id=document_id,
    )


def _readable(documents: str, user) -> Count:
    """How many ``documents`` of a run ``user`` can read, as the run itself shows."""
    visible = BaseService.filter_visible(Document, user)
    return Count(documents, filter=Q(**{f"{documents}__in": visible}))


def list_recent_extracts(
    *,
    corpus_id: int,
    user_id: int | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Return the most recent Extracts on this corpus visible to the user."""

    user = get_user_or_none(user_id)
    if not BaseService.is_readable(Corpus, corpus_id, user):
        raise ValueError(f"Corpus with id={corpus_id} does not exist.")

    capped_limit = _clamp_limit(limit, DEFAULT_RECENT_LIMIT)

    queryset = (
        BaseService.filter_visible(Extract, user)
        .filter(corpus_id=corpus_id)
        .annotate(document_count=_readable("documents", user))
        .order_by("-created")[:capped_limit]
    )
    # Reading an extract does not make its schema readable.
    fieldsets = BaseService.filter_visible(Fieldset, user).in_bulk(
        {extract.fieldset_id for extract in queryset}
    )

    results: list[dict[str, Any]] = []
    for extract in queryset:
        fieldset = fieldsets.get(extract.fieldset_id)
        results.append(
            {
                "id": extract.id,
                "name": extract.name,
                "fieldset_id": fieldset.id if fieldset else None,
                "fieldset_name": fieldset.name if fieldset else None,
                "created": extract.created.isoformat() if extract.created else None,
                "started": extract.started.isoformat() if extract.started else None,
                "finished": (
                    extract.finished.isoformat() if extract.finished else None
                ),
                "document_count": extract.document_count,
                "status": _extract_status(extract),
            }
        )

    return results


async def alist_recent_extracts(
    *,
    corpus_id: int,
    user_id: int | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Async variant of :func:`list_recent_extracts`."""
    return await _db_sync_to_async(list_recent_extracts)(
        corpus_id=corpus_id, user_id=user_id, limit=limit
    )


def list_analyzers(
    *,
    corpus_id: int,
    user_id: int | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """List Analyzers visible to the user that can be applied to this corpus."""

    user = get_user_or_none(user_id)
    if not BaseService.is_readable(Corpus, corpus_id, user):
        raise ValueError(f"Corpus with id={corpus_id} does not exist.")

    capped_limit = _clamp_limit(limit, DEFAULT_LIST_LIMIT)

    queryset = (
        BaseService.filter_visible(Analyzer, user).filter(disabled=False)
        # ``-created`` mirrors ``list_fieldsets`` so the discovery surface
        # is consistent. Previous ``order_by("id")`` was lexicographic
        # over CharField IDs like ``"gremlin.v2.analyzer"`` — deterministic
        # but unpredictable, and the position of any given analyzer would
        # shift whenever a new one with an ID earlier in the alphabet
        # was registered.
        .order_by("-created")[:capped_limit]
    )

    results: list[dict[str, Any]] = []
    for analyzer in queryset:
        results.append(
            {
                "id": analyzer.id,
                "description": analyzer.description,
                "host_gremlin_id": analyzer.host_gremlin_id,
                "task_name": analyzer.task_name,
                # Schemas larger than the inline cap are truncated to a
                # placeholder so a misbehaving analyzer can't blow up
                # every agent's context window on a discovery call.
                "input_schema": _summarise_input_schema(analyzer.input_schema),
                "is_public": analyzer.is_public,
            }
        )

    return results


async def alist_analyzers(
    *,
    corpus_id: int,
    user_id: int | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Async variant of :func:`list_analyzers`."""
    return await _db_sync_to_async(list_analyzers)(
        corpus_id=corpus_id, user_id=user_id, limit=limit
    )


def start_analysis(
    *,
    corpus_id: int,
    analyzer_id: str,
    user_id: int,
    document_ids: list[int] | None = None,
    analysis_input_data: dict | None = None,
    corpus_action_id: int | None = None,
    document_id: int | None = None,
    run_scope: RunScope | None = None,
) -> dict[str, Any]:
    """Create an Analysis and dispatch the configured analyzer.

    ``AnalysisLifecycleService`` decides about the corpus, the analyzer and its input, as
    for a run that a person starts. It drops internal arguments (an agent is exposed to
    prompt injection through document content) and refuses options that need a right of
    their own. Whether the rest fits the analyzer is for its task to say.
    """
    user = _require_user(user_id, "start_analysis")
    corpus = AnalysisLifecycleService.runnable_corpus(user, corpus_id)
    if corpus is None:
        raise PermissionError(f"User {user_id} cannot run analyzers on {corpus_id}.")
    analyzer = BaseService.get_or_none(Analyzer, analyzer_id, user)
    if analyzer is None:
        raise PermissionError(f"User {user_id} cannot access analyzer {analyzer_id}.")
    if analyzer.disabled:
        raise ValueError(f"Analyzer {analyzer_id} is disabled.")

    corpus_action = _resolve_corpus_action(
        corpus_action_id, corpus_id=corpus_id, tool_name="start_analysis"
    )
    target_ids = _resolve_target_document_ids(
        user,
        corpus,
        requested_ids=document_ids,
        agent_document_id=document_id,
    )
    if not target_ids:
        raise ValueError(
            f"No documents available to analyze on corpus {corpus_id} "
            "(after permission and scope filtering)."
        )

    analysis, error = AnalysisLifecycleService.start_document_analysis(
        user,
        analyzer_pk=analyzer.pk,
        corpus_pk=corpus.pk,
        document_pks=target_ids,
        analysis_input_data=analysis_input_data,
        corpus_action=corpus_action,
        run_scope=run_scope,
    )
    if analysis is None:
        raise ValueError(error)

    return {
        "analysis_id": analysis.id,
        "analyzer_id": analyzer.id,
        "analyzer_description": analyzer.description,
        "document_count": len(target_ids),
        "corpus_action_id": corpus_action.id if corpus_action else None,
        # Use the analysis-domain status constant (lowercase JobStatus
        # value) so the listing tool's normalisation produces the same
        # vocabulary on a subsequent poll. See ``_normalize_analysis_status``.
        "status": _ANALYSIS_STATUS_QUEUED,
    }


async def astart_analysis(
    *,
    corpus_id: int,
    analyzer_id: str,
    user_id: int,
    document_ids: list[int] | None = None,
    analysis_input_data: dict | None = None,
    corpus_action_id: int | None = None,
    document_id: int | None = None,
    run_scope: RunScope | None = None,
) -> dict[str, Any]:
    """Async variant of :func:`start_analysis`."""
    return await _db_sync_to_async(start_analysis)(
        corpus_id=corpus_id,
        analyzer_id=analyzer_id,
        user_id=user_id,
        document_ids=document_ids,
        analysis_input_data=analysis_input_data,
        corpus_action_id=corpus_action_id,
        document_id=document_id,
        run_scope=run_scope,
    )


def list_recent_analyses(
    *,
    corpus_id: int,
    user_id: int | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Return the most recent Analyses on this corpus visible to the user."""

    user = get_user_or_none(user_id)
    if not BaseService.is_readable(Corpus, corpus_id, user):
        raise ValueError(f"Corpus with id={corpus_id} does not exist.")

    capped_limit = _clamp_limit(limit, DEFAULT_RECENT_LIMIT)

    queryset = (
        BaseService.filter_visible(Analysis, user)
        .filter(analyzed_corpus_id=corpus_id)
        .annotate(document_count=_readable("analyzed_documents", user))
        .order_by("-created")[:capped_limit]
    )
    # Reading an analysis does not make its analyzer readable.
    analyzers = BaseService.filter_visible(Analyzer, user).in_bulk(
        {analysis.analyzer_id for analysis in queryset}
    )

    results: list[dict[str, Any]] = []
    for analysis in queryset:
        analyzer = analyzers.get(analysis.analyzer_id)
        results.append(
            {
                "id": analysis.id,
                "analyzer_id": analyzer.id if analyzer else None,
                "analyzer_description": analyzer.description if analyzer else None,
                # Normalise the model-sourced ``JobStatus`` to the same
                # lowercase vocabulary ``start_analysis`` emits, so an
                # agent polling immediately after dispatch sees a stable
                # value rather than a case-shift mid-lifecycle.
                "status": _normalize_analysis_status(analysis.status),
                # ``created`` mirrors ``list_recent_extracts`` — an agent
                # polling immediately after ``start_analysis`` would
                # otherwise see ``analysis_started=null`` /
                # ``analysis_completed=null`` with no timestamp to
                # confirm the record exists.
                "created": (analysis.created.isoformat() if analysis.created else None),
                "analysis_started": (
                    analysis.analysis_started.isoformat()
                    if analysis.analysis_started
                    else None
                ),
                "analysis_completed": (
                    analysis.analysis_completed.isoformat()
                    if analysis.analysis_completed
                    else None
                ),
                "document_count": analysis.document_count,
                "error_message": analysis.error_message,
            }
        )

    return results


async def alist_recent_analyses(
    *,
    corpus_id: int,
    user_id: int | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Async variant of :func:`list_recent_analyses`."""
    return await _db_sync_to_async(list_recent_analyses)(
        corpus_id=corpus_id, user_id=user_id, limit=limit
    )

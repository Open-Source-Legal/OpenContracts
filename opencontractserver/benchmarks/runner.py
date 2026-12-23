"""End-to-end benchmark runner.

``run_benchmark`` glues the adapter, loader, extract pipeline, retrieval
probe, metrics, and report into a single call.  Callers (management command,
notebooks, tests) just hand it an adapter and a user and get back a
:class:`BenchmarkReport`.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from django.utils import timezone

from opencontractserver.benchmarks.adapters.base import BaseBenchmarkAdapter
from opencontractserver.benchmarks.loader import (
    LoadedBenchmark,
    force_celery_eager,
    load_benchmark_into_corpus,
)
from opencontractserver.benchmarks.metrics import (
    char_precision,
    char_precision_cross_doc,
    char_precision_paper,
    char_recall,
    char_recall_cross_doc,
    char_recall_paper,
    contains_verbatim_span,
    document_probe_scores,
    exact_match,
    overlaps_any,
    token_f1,
    token_recall,
)
from opencontractserver.benchmarks.report import (
    BenchmarkReport,
    TaskResult,
    extract_usage_from_llm_log,
)
from opencontractserver.benchmarks.retrieval import (
    RetrievalResult,
    probe_retrieval,
)
from opencontractserver.constants.benchmarks import (
    BENCHMARK_DEFAULT_MODEL,
    BENCHMARK_DEFAULT_TOP_K,
)
from opencontractserver.extracts.models import Datacell
from opencontractserver.llms.vector_stores.core_vector_stores import SearchMode
from opencontractserver.tasks.data_extract_tasks import doc_extract_query_task

logger = logging.getLogger(__name__)


def run_benchmark(
    adapter: BaseBenchmarkAdapter,
    *,
    user,
    model: str = BENCHMARK_DEFAULT_MODEL,
    top_k: int = BENCHMARK_DEFAULT_TOP_K,
    run_dir: Path | str | None = None,
    corpus_title: str | None = None,
    run_label: str | None = None,
    use_eager_ingestion: bool = True,
    write_report: bool = True,
    extraction_concurrency: int = 1,
    retrieval_only: bool = False,
    corpus_wide: bool = False,
    search_mode: SearchMode = "hybrid",
    character_budget: int | None = None,
    disable_reranking: bool = False,
) -> BenchmarkReport:
    """Materialize, execute, evaluate, and (optionally) persist a benchmark run.

    Args:
        adapter: Configured benchmark adapter (e.g. ``LegalBenchRAGAdapter``).
        user: Django user that will own the created objects.
        model: LLM identifier passed to the extraction agent.  Any string
            pydantic-ai accepts is fine (``"openai:gpt-4o"``,
            ``"anthropic:claude-opus-4-6"``, etc.).
        top_k: How many annotations the retrieval probe returns.
        run_dir: Directory to write ``report.json`` / ``report.csv`` /
            ``config.json`` under.  Defaults to
            ``./benchmark_runs/<timestamp>_<adapter>_<model>/``.
        corpus_title: Optional override for the loader's generated corpus
            title.  Useful when reproducing a run.
        run_label: Optional short label that gets stitched into the
            default ``run_dir`` name.
        use_eager_ingestion: Force celery into eager mode while ingesting
            documents so sentence annotations exist before extraction runs.
            Tests and notebooks should leave this on.
        write_report: When False, skip writing ``report.json`` / ``.csv``
            and just return the in-memory :class:`BenchmarkReport`.  Tests
            use this to avoid touching the filesystem.

    Note:
        Extraction always runs under ``force_celery_eager()`` so that child
        tasks dispatched by ``doc_extract_query_task`` are executed in-process
        and complete before ``_evaluate()`` inspects the datacells.
        Non-eager extraction is not yet supported; support will be added
        once the evaluator learns to wait on real broker-backed tasks.

    Returns:
        The populated :class:`BenchmarkReport`.
    """
    if character_budget is not None and character_budget < 1:
        raise ValueError("character_budget must be positive")
    if search_mode not in ("fts", "vector", "hybrid"):
        raise ValueError("Unknown retrieval mode")
    config: dict[str, object] = {
        "model": model,
        "top_k": top_k,
        "run_label": run_label,
        "started_at": timezone.now().isoformat(),
    }

    logger.info(
        "Starting benchmark run: adapter=%s model=%s top_k=%s",
        adapter.name or type(adapter).__name__,
        model,
        top_k,
    )

    loaded = load_benchmark_into_corpus(
        adapter,
        user=user,
        corpus_title=corpus_title,
        use_eager_ingestion=use_eager_ingestion,
    )

    # Transparency: surface the embedder actually in use for retrieval so
    # reviewers do not accidentally evaluate the TestEmbedder stub.  The
    # warning fires loudly when the corpus was frozen against a test
    # embedder, since that is a common silent-fallback footgun when running
    # the harness through the test.yml compose stack.
    embedder_path = (
        loaded.corpus.preferred_embedder or loaded.corpus.created_with_embedder or ""
    )
    config["embedder"] = embedder_path
    config["embedder_created_with"] = loaded.corpus.created_with_embedder or ""
    logger.info(
        "Benchmark corpus embedder: preferred=%s created_with=%s",
        loaded.corpus.preferred_embedder,
        loaded.corpus.created_with_embedder,
    )
    if "TestEmbedder" in embedder_path or "test_embedder" in embedder_path:
        logger.warning(
            "Benchmark corpus is bound to a TEST/fake embedder (%s). "
            "Retrieval metrics will be meaningless. See docs/extract_and_retrieval/"
            "benchmarking.md — configure PipelineSettings.default_embedder and "
            "component_settings before running against real data.",
            embedder_path,
        )

    if not retrieval_only:
        # Match the agent's per-call retrieval budget to the probe's so
        # citation_char_recall and probe_char_recall can be compared
        # directly. The agent's production default (similarity_top_k=10)
        # would otherwise systematically under-retrieve relative to a
        # probe configured for ``top_k=32``.
        _run_extraction(
            loaded=loaded,
            model=model,
            concurrency=extraction_concurrency,
            similarity_top_k=top_k,
        )
    else:
        logger.info(
            "retrieval_only=True: skipping agent extraction; only the "
            "single-shot top-k probe will be scored (LegalBench-RAG parity)."
        )
    config["retrieval_only"] = retrieval_only

    config["corpus_wide"] = corpus_wide
    config["search_mode"] = search_mode
    config["character_budget"] = character_budget
    config["disable_reranking"] = disable_reranking
    task_results = _evaluate(
        loaded=loaded,
        top_k=top_k,
        user_id=user.id,
        corpus_wide=corpus_wide,
        search_mode=search_mode,
        character_budget=character_budget,
        disable_reranking=disable_reranking,
    )

    config["finished_at"] = timezone.now().isoformat()
    report = BenchmarkReport(
        adapter=loaded.adapter_description,
        config=dict(config),  # snapshot; avoid aliasing with the mutable local
        corpus_id=loaded.corpus.id,
        extract_id=loaded.extract.id,
        task_results=task_results,
    )
    # compute_aggregates() is auto-called unconditionally by __post_init__.

    if write_report:
        resolved_run_dir = _resolve_run_dir(
            run_dir=run_dir,
            adapter_name=adapter.name or type(adapter).__name__,
            model=model,
            run_label=run_label,
        )
        report.write(resolved_run_dir)
        _write_run_config(
            run_dir=resolved_run_dir,
            adapter_description=loaded.adapter_description,
            config=config,
            corpus_id=loaded.corpus.id,
            extract_id=loaded.extract.id,
            gold_by_datacell_id=loaded.gold_by_datacell_id,
        )
        logger.info("Benchmark report written to %s", resolved_run_dir)

    logger.info(
        "Benchmark run finished: tasks=%d success_rate=%.3f f1=%.3f "
        "citation_span_overlaps_gold=%.3f probe_recall@%d=%.3f "
        "total_tokens=%d (in=%d out=%d, mean=%.0f/task, requests=%d)",
        int(report.aggregates["task_count"]),
        report.aggregates["extraction_success_rate"],
        report.aggregates["answer_token_f1"],
        report.aggregates["citation_span_overlaps_gold"],
        top_k,
        report.aggregates["probe_recall_at_k"],
        int(report.aggregates["total_tokens_sum"]),
        int(report.aggregates["input_tokens_sum"]),
        int(report.aggregates["output_tokens_sum"]),
        report.aggregates["total_tokens_mean"],
        int(report.aggregates["llm_requests_sum"]),
    )
    return report


# --------------------------------------------------------------------------- #
# Internals
# --------------------------------------------------------------------------- #


def _run_extraction(
    *,
    loaded: LoadedBenchmark,
    model: str,
    concurrency: int = 1,
    similarity_top_k: int | None = None,
) -> None:
    """Invoke the production extract task for every datacell.

    With ``concurrency=1`` cells are processed serially (original behavior).
    With ``concurrency > 1`` a ThreadPoolExecutor runs up to N cells in
    parallel. Each thread gets its own event loop via ``asyncio.run`` inside
    the celery task's sync wrapper, so this is safe as long as the remote
    LLM can handle the fan-out.

    ``similarity_top_k`` is plumbed into the agent's retrieval tools when
    set; otherwise the production default (10) is used. Benchmarks that
    want to compare agent citations against a probe at the same retrieval
    budget should pass the probe's ``top_k`` here so the agent sees the
    same per-call chunk count.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    ctx = force_celery_eager()

    def _run_one(cell_id: int) -> None:
        kwargs: dict[str, object] = {"model_override": model}
        if similarity_top_k is not None:
            kwargs["similarity_top_k"] = similarity_top_k
        doc_extract_query_task.apply(args=[cell_id], kwargs=kwargs)

    with ctx:
        if concurrency <= 1:
            for cell in loaded.datacells:
                try:
                    _run_one(cell.id)
                except Exception as exc:  # pragma: no cover - defensive
                    logger.exception(
                        "Extract task raised for datacell %s: %s", cell.id, exc
                    )
            return

        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futures = {
                pool.submit(_run_one, cell.id): cell.id for cell in loaded.datacells
            }
            for fut in as_completed(futures):
                cell_id = futures[fut]
                try:
                    fut.result()
                except Exception as exc:  # pragma: no cover - defensive
                    logger.exception(
                        "Extract task raised for datacell %s: %s", cell_id, exc
                    )


def _evaluate(
    *,
    loaded: LoadedBenchmark,
    top_k: int,
    user_id: int,
    corpus_wide: bool = False,
    search_mode: SearchMode = "hybrid",
    character_budget: int | None = None,
    disable_reranking: bool = False,
) -> list[TaskResult]:
    """Compute answer, retrieval, and citation metrics for every datacell."""
    task_results: list[TaskResult] = []

    # Bulk-fetch all datacells in one query to avoid N+1 per-cell SELECTs.
    # Prefetch ``sources`` so we can score the agent's own citations against
    # the gold spans without a second round-trip per cell.
    cell_ids = [c.id for c in loaded.datacells]
    refreshed = {
        c.id: c
        for c in Datacell.objects.select_related("column")
        .prefetch_related("sources")
        .filter(id__in=cell_ids)
    }

    for cell in loaded.datacells:
        cell = refreshed.get(cell.id, cell)
        gold_entry = loaded.gold_by_datacell_id.get(cell.id, {})
        gold_answer = gold_entry.get("gold_answer", "")
        gold_spans_raw = gold_entry.get("gold_spans", [])
        gold_spans: list[tuple[int, int]] = [
            (int(s[0]), int(s[1])) for s in gold_spans_raw if len(s) == 2
        ]
        tags = list(gold_entry.get("tags", []))
        query = gold_entry.get("query", cell.column.query or "")
        document_key = gold_entry.get("document_key", "")

        prediction = _extract_prediction_string(cell)
        extraction_ok = cell.failed is None and cell.completed is not None
        error = cell.stacktrace if cell.failed is not None else None

        # Score the agent's grounded citations linked into
        # ``Datacell.sources``.  This is the TRUE retrieval signal — what
        # the retrieval tools surfaced during extraction — independent of
        # the synthetic top-k probe run by :func:`_probe_retrieval_safely`.
        cited_spans, cited_texts = _extract_cited_spans_and_text(cell)

        usage = extract_usage_from_llm_log(cell.llm_call_log)

        retrieval = _probe_retrieval_safely(
            corpus_id=loaded.corpus.id,
            document_id=cell.document_id,
            query_text=query,
            top_k=top_k,
            user_id=user_id,
            corpus_wide=corpus_wide,
            search_mode=search_mode,
            character_budget=character_budget,
            disable_reranking=disable_reranking,
        )

        probe_recall, probe_precision, probe_iou = document_probe_scores(
            retrieval.spans, retrieval.document_ids, cell.document_id, gold_spans, top_k
        )

        # Use the shared overlap helper from ``metrics`` so the citation-hit
        # definition stays in lockstep with ``recall_at_k`` / ``char_iou``
        # rather than reimplementing interval-intersection logic inline.
        citation_span_hit = float(overlaps_any(cited_spans, gold_spans))
        # Separate sources may be disjoint or returned in arbitrary order.
        citation_verbatim_hit = float(
            any(contains_verbatim_span(text, gold_answer) for text in cited_texts)
        )

        task_results.append(
            TaskResult(
                datacell_id=cell.id,
                task_id=gold_entry.get("task_id", ""),
                document_key=document_key,
                query=query,
                prediction=prediction,
                gold_answer=gold_answer,
                retrieved_spans=list(retrieval.spans),
                retrieved_annotation_ids=list(retrieval.annotation_ids),
                gold_spans=gold_spans,
                cited_spans=cited_spans,
                citation_count=len(cited_spans),
                answer_exact_match=exact_match(prediction, gold_answer),
                answer_token_f1=token_f1(prediction, gold_answer),
                answer_token_recall=token_recall(prediction, gold_answer),
                answer_contains_verbatim_span=contains_verbatim_span(
                    prediction, gold_answer
                ),
                probe_recall_at_k=probe_recall,
                probe_precision_at_k=probe_precision,
                probe_char_iou=probe_iou,
                # When the probe is corpus-wide, retrieved spans may come
                # from non-target documents.  Use the cross-doc-aware
                # variants so intersection is filtered to the target doc
                # (LB-RAG's ``file_path`` equality check) while the
                # precision denominator still reflects the full retrieval
                # volume — a wrong-doc hit is a precision cost but not a
                # recall contribution.  In per-document mode every
                # retrieved annotation belongs to the target doc, so the
                # cross-doc variants return identical numbers to the
                # single-doc ones — safe to use unconditionally.
                # Headline numbers use the PAPER-FAITHFUL formulas
                # (per-pair overlap accumulation, no merging) so they are
                # directly quotable against the paper without a
                # "near-the-same-formula" caveat. The merged ``cross_doc``
                # variants are kept on the row below as a sanity column —
                # they will diverge from the paper variants only when
                # retrieved spans overlap each other (rare for
                # paragraph/sliding-window chunkers, possible for
                # sentence chunkers).
                probe_char_recall=char_recall_paper(
                    retrieval.spans,
                    retrieval.document_ids,
                    cell.document_id,
                    gold_spans,
                ),
                probe_char_precision=char_precision_paper(
                    retrieval.spans,
                    retrieval.document_ids,
                    cell.document_id,
                    gold_spans,
                ),
                probe_char_recall_merged=char_recall_cross_doc(
                    retrieval.spans,
                    retrieval.document_ids,
                    cell.document_id,
                    gold_spans,
                ),
                probe_char_precision_merged=char_precision_cross_doc(
                    retrieval.spans,
                    retrieval.document_ids,
                    cell.document_id,
                    gold_spans,
                ),
                citation_char_recall=char_recall(cited_spans, gold_spans),
                citation_char_precision=char_precision(cited_spans, gold_spans),
                citation_span_overlaps_gold=citation_span_hit,
                citation_text_contains_gold_span=citation_verbatim_hit,
                input_tokens=usage["input_tokens"],
                output_tokens=usage["output_tokens"],
                total_tokens=usage["total_tokens"],
                # ``extract_usage_from_llm_log`` always populates this with
                # an int (count of response messages), but the parser's
                # return-type widens to ``int | None`` for the token-count
                # entries; cast the request count back to int explicitly so
                # mypy doesn't inherit the wider union.
                llm_requests=usage["llm_requests"] or 0,
                extraction_ok=extraction_ok,
                error=error,
                tags=tags,
            )
        )

    return task_results


def _extract_cited_spans_and_text(cell) -> tuple[list[tuple[int, int]], list[str]]:
    """Return (citation char spans, individual citation texts) for ``cell``.

    Citations are the :class:`Annotation` rows the extract pipeline attached
    to ``cell.sources`` after grounding the LLM answer back to the document.
    Each annotation stores ``{"start": int, "end": int}`` in ``json`` (for
    text documents) plus the quoted text in ``raw_text``.  Non-text or
    malformed payloads are skipped silently.
    """
    spans: list[tuple[int, int]] = []
    texts: list[str] = []
    for src in cell.sources.all():
        payload = src.json if isinstance(src.json, dict) else {}
        start = payload.get("start")
        end = payload.get("end")
        if isinstance(start, int) and isinstance(end, int) and end >= start:
            spans.append((start, end))
        if src.raw_text:
            texts.append(src.raw_text)
    return spans, texts


def _probe_retrieval_safely(
    *,
    corpus_id: int,
    document_id: int,
    query_text: str,
    top_k: int,
    user_id: int,
    corpus_wide: bool = False,
    search_mode: SearchMode = "hybrid",
    character_budget: int | None = None,
    disable_reranking: bool = False,
) -> RetrievalResult:
    """Swallow retrieval errors so a broken probe can't tank the whole run."""
    try:
        return probe_retrieval(
            corpus_id=corpus_id,
            document_id=document_id,
            query_text=query_text,
            top_k=top_k,
            user_id=user_id,
            corpus_wide=corpus_wide,
            search_mode=search_mode,
            character_budget=character_budget,
            disable_reranking=disable_reranking,
        )
    except Exception as exc:
        # Broad catch is intentional — the probe runs once per datacell and
        # we'd rather degrade to zero retrieval hits than abort the whole run
        # because one document hit a transient DB/embedder error.  Logging
        # with ``exc_info=True`` preserves the traceback for diagnosis
        # instead of silently swallowing it.
        logger.warning(
            "Retrieval probe failed for document %s: %s",
            document_id,
            exc,
            exc_info=True,
        )
        return RetrievalResult(
            annotation_ids=[], spans=[], similarity_scores=[], document_ids=[]
        )


def _extract_prediction_string(cell: Datacell) -> str:
    """Coerce a datacell's extracted value to a string for F1 comparison.

    ``Datacell.data`` is a JSON dict written by ``doc_extract_query_task``.
    The extraction result is nested under the ``"data"`` key, i.e.
    ``{"data": <value>}`` where ``<value>`` is whatever the structured-
    response agent returned (typically a string, list, or dict).
    """
    data = cell.data or {}
    payload = data.get("data") if isinstance(data, dict) else None
    if payload is None:
        return ""
    if isinstance(payload, str):
        return payload
    if isinstance(payload, (list, tuple)):
        return " ".join(str(item) for item in payload)
    if isinstance(payload, dict):
        return json.dumps(payload, ensure_ascii=False)
    return str(payload)


def _resolve_run_dir(
    *,
    run_dir: Path | str | None,
    adapter_name: str,
    model: str,
    run_label: str | None,
) -> Path:
    if run_dir is not None:
        return Path(run_dir)
    timestamp = timezone.now().strftime("%Y%m%d-%H%M%S")
    safe_model = model.replace("/", "-").replace(":", "-")
    label = f"_{run_label}" if run_label else ""
    return (
        Path.cwd()
        / "benchmark_runs"
        / f"{timestamp}_{adapter_name}{label}_{safe_model}"
    )


def _write_run_config(
    *,
    run_dir: Path,
    adapter_description: dict,
    config: dict,
    corpus_id: int,
    extract_id: int,
    gold_by_datacell_id: dict,
) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "config.json").write_text(
        json.dumps(
            {
                "adapter": adapter_description,
                "config": config,
                "corpus_id": corpus_id,
                "extract_id": extract_id,
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (run_dir / "gold.json").write_text(
        json.dumps(
            {str(k): v for k, v in gold_by_datacell_id.items()},
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

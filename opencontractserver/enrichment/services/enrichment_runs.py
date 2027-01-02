"""Starting the jobs that find references in a corpus and fetch what they refer to."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from typing import Any, NamedTuple

from django.db import transaction

from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.analyzer.services.analysis_lifecycle_service import (
    AnalysisLifecycleService,
)
from opencontractserver.annotations.models import AuthorityFrontier
from opencontractserver.enrichment import constants as C
from opencontractserver.enrichment.services.authority_permissions import (
    DENIED,
    LLM_TIER_DENIED,
    administers_authorities,
    may_use_llm_tier,
)
from opencontractserver.enrichment.services.crawl_authorities_service import (
    CrawlAuthoritiesService,
)
from opencontractserver.enrichment.services.enrichment_service import EnrichmentService
from opencontractserver.shared.services.base import BaseService
from opencontractserver.shared.services.conventions import ServiceResult
from opencontractserver.types.enums import PermissionTypes

logger = logging.getLogger(__name__)


class StartedRuns(NamedTuple):
    """The analyses that are queued. ``missing`` says why the other job is not."""

    analyses: list[Analysis]
    missing: str = ""


class _Job(NamedTuple):
    task_name: str
    analyzer: Callable[[int], Analyzer]
    settings: dict[str, Any] | None
    is_active: str


class EnrichmentRunService(BaseService):
    """What a person may start, and with which limits."""

    NOTHING_CHOSEN = "Select at least one job (runEnrichment or runCrawl)."
    NO_ROWS = "No valid authority rows selected."

    # field -> (minimum, maximum) for the limits of a crawl. ``maximum=None`` means "no
    # upper bound": for ``min_demand`` a HIGHER value is MORE selective (it skips more
    # frontier rows), so it is cheaper, never a resource risk — only a floor is enforced
    # (mirrors the crawl analyzer input schema, which sets only ``minimum: 0`` on
    # min_demand). The remaining bounds gate the EXPENSIVE direction, so they are capped
    # at the safe default.
    CRAWL_BOUND_LIMITS: dict[str, tuple[int, int | None]] = {
        "max_depth": (0, C.CRAWL_MAX_ALLOWED_DEPTH),
        "min_demand": (0, None),
        "max_authorities": (1, C.CRAWL_DEFAULT_MAX_AUTHORITIES),
        "per_jurisdiction_cap": (1, C.CRAWL_DEFAULT_PER_JURISDICTION_CAP),
        # A zero token budget disables the crawl loop's budget stop check; require
        # a positive budget when callers override the safe default.
        "token_budget": (1, C.CRAWL_DEFAULT_TOKEN_BUDGET),
    }

    @classmethod
    def start(
        cls,
        user: Any,
        corpus_pk: Any,
        *,
        enrich: bool = True,
        crawl: bool = False,
        use_llm: bool = False,
        reference_types: Iterable[str] = (),
        crawl_bounds: Mapping[str, int] | None = None,
    ) -> ServiceResult[StartedRuns]:
        """Queue the detection of references in a corpus, the crawl for authorities, or both.

        It takes what any analysis of a corpus takes (``runnable_corpus``), and the LLM
        tier an authority administrator. Each of the two runs once at a time in a corpus.
        If only the crawl cannot start, the detection still does.
        """
        # Before anything that tells something about the corpus, such as that a job is
        # already running, and before anything is written. Seeing an analysis takes READ
        # on it, so READ on the corpus is not enough to hear of one.
        # ``start_document_analysis`` asks again.
        if AnalysisLifecycleService.runnable_corpus(user, corpus_pk) is None:
            return ServiceResult.failure(DENIED)
        if not enrich and not crawl:
            return ServiceResult.failure(cls.NOTHING_CHOSEN)

        jobs = []
        if enrich:
            if not may_use_llm_tier(user, use_llm):
                return ServiceResult.failure(LLM_TIER_DENIED)
            settings: dict[str, Any] = {"use_llm": use_llm}
            jobs.append(
                _Job(
                    C.ENRICHMENT_ANALYZER_TASK,
                    EnrichmentService.get_or_create_analyzer,
                    settings,
                    "An enrichment analysis is already queued or running.",
                )
            )
        if crawl:
            bounds = dict(crawl_bounds or {})
            if error := cls._bounds_error(bounds):
                return ServiceResult.failure(error)
            jobs.append(
                _Job(
                    C.CRAWL_ANALYZER_TASK,
                    CrawlAuthoritiesService.get_or_create_analyzer,
                    bounds or None,
                    "An authority crawl is already queued or running.",
                )
            )
        if enrich and reference_types:
            # Without a choice the analyzer looks for its default types. An unknown one is
            # refused: left out, it could leave no choice, which means all of them.
            types = list(reference_types)
            unknown = [each for each in types if each not in C.ALL_REFERENCE_TYPES]
            if unknown:
                return ServiceResult.failure(
                    f"Unknown reference type(s): {', '.join(map(str, unknown))}. "
                    f"Valid types: {', '.join(C.ALL_REFERENCE_TYPES)}."
                )
            settings["types"] = types
        return cls._dispatch(user, corpus_pk, jobs)

    @classmethod
    def _dispatch(
        cls, user: Any, corpus_pk: Any, jobs: list[_Job]
    ) -> ServiceResult[StartedRuns]:
        # The duplicate-job guard and the analysis creation run as one atomic
        # unit while holding a row lock on the corpus, so two concurrent requests
        # for the same corpus cannot both read "no active job" and both dispatch
        # (TOCTOU). The on_commit-queued Celery tasks fire only after this commits.
        started: list[Analysis] = []
        with transaction.atomic():
            AnalysisLifecycleService.lock_corpus_for_dispatch(corpus_pk)
            for job in jobs:
                if AnalysisLifecycleService.active_analysis_exists(
                    corpus_pk, job.task_name
                ):
                    return ServiceResult.failure(job.is_active)
            for job in jobs:
                analyzer = job.analyzer(user.id)
                logger.info(
                    "Dispatching %s analyzer_pk=%s corpus_pk=%s user=%s",
                    job.task_name,
                    analyzer.pk,
                    corpus_pk,
                    user.id,
                )
                result = AnalysisLifecycleService.start_document_analysis(
                    user,
                    analyzer_pk=analyzer.pk,
                    corpus_pk=corpus_pk,
                    analysis_input_data=job.settings,
                )
                if result.value is None:
                    if started:
                        # The detection is queued. Reported as a failure, it would be
                        # started once more.
                        return ServiceResult.success(StartedRuns(started, result.error))
                    return ServiceResult.failure(result.error)
                started.append(result.value)
        return ServiceResult.success(StartedRuns(started))

    @classmethod
    def _bounds_error(cls, bounds: Mapping[str, int]) -> str:
        for field, value in bounds.items():
            minimum, maximum = cls.CRAWL_BOUND_LIMITS[field]
            if maximum is None and value < minimum:
                return f"{field} must be at least {minimum}."
            if maximum is not None and not minimum <= value <= maximum:
                return f"{field} must be between {minimum} and {maximum}."
        return ""

    @classmethod
    def discover(cls, user: Any, frontier_pks: Iterable[int]) -> ServiceResult[int]:
        """Queue the discovery of these authorities, for an authority administrator.

        Returns how many they are. The answer to anybody else does not say whether the
        rows exist.
        """
        if not administers_authorities(user, AuthorityFrontier, PermissionTypes.UPDATE):
            return ServiceResult.failure(DENIED)
        pks = list(dict.fromkeys(frontier_pks))
        if not pks:
            return ServiceResult.failure(cls.NO_ROWS)
        # One task goes through the rows one after the other, so it has to end some time.
        # Too many are refused and not cut off: the rest can be sent again.
        if len(pks) > C.AUTHORITY_DISCOVERY_MAX_BATCH:
            return ServiceResult.failure(
                "Too many authorities selected "
                f"(max {C.AUTHORITY_DISCOVERY_MAX_BATCH} per run)."
            )
        from opencontractserver.tasks.corpus_tasks import discover_selected_authorities

        logger.info("Dispatching discovery for %s rows user=%s", len(pks), user.id)
        discover_selected_authorities.delay(frontier_ids=pks, creator_id=user.id)
        return ServiceResult.success(len(pks))

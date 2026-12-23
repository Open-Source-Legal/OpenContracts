"""Bounded recursive authority crawl (BFS over the AuthorityFrontier).

Seeds the frontier from wanted_authorities (depth 0), then repeatedly dequeues
the highest-demand queued row, discovers and bootstraps it, and on 'ingested'
re-extracts the new authority document's outbound citations to seed the frontier
at depth+1.  Stops on bounds (max_depth, authority cap, per-jurisdiction cap,
min-demand floor, token budget) — every stop reason is in the summary dict.
"""

from __future__ import annotations

import logging
from collections import Counter

from opencontractserver.annotations.models import AuthorityFrontier
from opencontractserver.enrichment import constants as C
from opencontractserver.enrichment.services.authority_discovery_service import (
    AuthorityDiscoveryService,
)
from opencontractserver.enrichment.services.authority_frontier_service import (
    AuthorityFrontierService,
)
from opencontractserver.enrichment.services.corpus_reference_service import (
    CorpusReferenceService,
)
from opencontractserver.enrichment.services.enrichment_service import EnrichmentService
from opencontractserver.shared.services.base import BaseService
from opencontractserver.users.models import User
from opencontractserver.utils.numbers import clamp_int

logger = logging.getLogger(__name__)


class CrawlAuthoritiesService(BaseService):
    """Drive a bounded BFS over the authority frontier."""

    @staticmethod
    def get_analyzer():
        """Lookup-only twin of :meth:`get_or_create_analyzer`.

        Returns the converged crawl ``Analyzer`` row, or ``None`` when none is
        registered yet.  Use this when absence means "feature unavailable"
        rather than a row to create.
        """
        from opencontractserver.analyzer.models import Analyzer

        return Analyzer.objects.filter(task_name=C.CRAWL_ANALYZER_TASK).first()

    @staticmethod
    def get_or_create_analyzer(creator_id: int):
        """Converge on THE crawl ``Analyzer`` row.

        ``task_name`` is unique; reuses an existing row before creating a new
        one keyed on :attr:`~opencontractserver.enrichment.constants.CRAWL_ANALYZER_ID`.
        Every code path that needs the crawl analyzer must go through here (or
        :meth:`get_analyzer` for lookup-only callers) so the converge logic
        exists exactly once.
        """
        from opencontractserver.analyzer.models import Analyzer

        analyzer = CrawlAuthoritiesService.get_analyzer()
        if analyzer is None:
            analyzer, _ = Analyzer.objects.get_or_create(
                id=C.CRAWL_ANALYZER_ID,
                defaults={
                    "task_name": C.CRAWL_ANALYZER_TASK,
                    "description": C.CRAWL_ANALYZER_TITLE,
                    "is_public": True,
                    "creator_id": creator_id,
                },
            )
        return analyzer

    @staticmethod
    def _sanitize_token_budget(value: int) -> int:
        """Token budget for a server-capped run — always bounded.

        The BFS loop treats ``token_budget <= 0`` as "unbounded" (the budget
        check is skipped). A user/LLM-controlled, security-capped path must never
        run unbounded, so a non-positive (or non-integer) request maps to the
        bounded default rather than to ``0`` — clamping ``lower=0`` would let
        ``token_budget=-1`` slip through to the unbounded sentinel. Positive
        requests are clamped into ``[1, CRAWL_MAX_TOKEN_BUDGET]``.
        """
        try:
            number = int(value)
        except (TypeError, ValueError):
            return C.CRAWL_DEFAULT_TOKEN_BUDGET
        if number <= 0:
            return C.CRAWL_DEFAULT_TOKEN_BUDGET
        return min(number, C.CRAWL_MAX_TOKEN_BUDGET)

    @classmethod
    def _sanitize_bounds(
        cls,
        *,
        max_depth: int,
        min_demand: int,
        max_authorities: int,
        per_jurisdiction_cap: int,
        token_budget: int,
    ) -> dict[str, int]:
        """Apply hard server caps to model/user-controlled crawl parameters."""
        return {
            "max_depth": clamp_int(max_depth, lower=0, upper=C.CRAWL_MAX_MAX_DEPTH),
            "min_demand": clamp_int(min_demand, lower=0, upper=C.CRAWL_MAX_MIN_DEMAND),
            "max_authorities": clamp_int(
                max_authorities, lower=0, upper=C.CRAWL_MAX_MAX_AUTHORITIES
            ),
            # per_jurisdiction_cap=0 parks every dequeued row (blocks the run),
            # so clamp to a floor of 1 rather than 0 — a negative/zero request
            # must not silently halt the whole crawl.
            "per_jurisdiction_cap": clamp_int(
                per_jurisdiction_cap,
                lower=C.CRAWL_MIN_PER_JURISDICTION_CAP,
                upper=C.CRAWL_MAX_PER_JURISDICTION_CAP,
            ),
            "token_budget": cls._sanitize_token_budget(token_budget),
        }

    @classmethod
    def crawl(
        cls,
        *,
        creator_id: int,
        corpus_id: int | None = None,
        max_depth: int = C.CRAWL_DEFAULT_MAX_DEPTH,
        min_demand: int = C.CRAWL_DEFAULT_MIN_DEMAND,
        max_authorities: int = C.CRAWL_DEFAULT_MAX_AUTHORITIES,
        per_jurisdiction_cap: int = C.CRAWL_DEFAULT_PER_JURISDICTION_CAP,
        token_budget: int = C.CRAWL_DEFAULT_TOKEN_BUDGET,
        make_public: bool = True,
        log=logger.info,
    ) -> dict:
        """Run a bounded BFS crawl over the authority frontier.

        Seeds depth-0 rows from the Wanted Authorities aggregation, then
        iterates the BFS loop until one of four hard caps is hit or the
        frontier is drained.  Returns a full summary dict — no silent
        truncation of outcomes, blocked tallies, or the residual census.

        Args:
            creator_id: PK of the user who will own discovered authority corpora.
            corpus_id: If given, restrict the Wanted Authorities seed to one
                corpus.  None = all visible corpora.
            max_depth: Authority-to-authority hops past depth-0 seeds.
            min_demand: Skip frontier rows with mention_count below this floor.
            max_authorities: Hard cap on ``discover_and_bootstrap`` calls per run.
            per_jurisdiction_cap: Max ingests per jurisdiction code per run.
                Cap-blocked rows are parked at ``deferred_cap`` so they are not
                re-dequeued in the same run (termination guarantee).
            token_budget: Cumulative estimated tokens (text length / 4) before
                stopping.  Sanitized for this capped path: a non-positive request
                maps to ``CRAWL_DEFAULT_TOKEN_BUDGET`` (never unbounded), positive
                values are clamped to ``CRAWL_MAX_TOKEN_BUDGET``.
            make_public: Publish discovered authority corpora (default True).
            log: Callable used for progress messages (default ``logger.info``).

        Returns:
            Summary dict with keys:
                corpus_id, stop_reason, max_depth, min_demand, max_authorities,
                per_jurisdiction_cap, token_budget, tokens_spent_estimate,
                seed_created, seed_updated, authorities_ingested, children_seeded,
                outcomes, blocked_by_bound, per_jurisdiction, frontier_residual.
        """
        bounds = cls._sanitize_bounds(
            max_depth=max_depth,
            min_demand=min_demand,
            max_authorities=max_authorities,
            per_jurisdiction_cap=per_jurisdiction_cap,
            token_budget=token_budget,
        )
        max_depth = bounds["max_depth"]
        min_demand = bounds["min_demand"]
        max_authorities = bounds["max_authorities"]
        per_jurisdiction_cap = bounds["per_jurisdiction_cap"]
        token_budget = bounds["token_budget"]

        user = User.objects.get(pk=creator_id)

        # --- depth-0 seed from the Wanted Authorities aggregation ---------------
        seed = AuthorityFrontierService.seed_from_wanted_authorities(
            user, corpus_id=corpus_id
        )
        log(
            "crawl seed: created=%s updated=%s",
            seed["frontier_created"],
            seed["frontier_updated"],
        )
        # seed_from_wanted_authorities ALWAYS returns "queued_keys"; key off it
        # directly (no ``else None`` fallback) so the crawl is unconditionally
        # scoped to the keys this run seeded. A None here would make
        # dequeue_queued drop its ``canonical_key__in`` filter and claim rows
        # from the global frontier — the exact isolation regression this scoping
        # exists to prevent — so fail loud on a malformed seed rather than
        # silently widen the crawl.
        crawl_keys = set(seed["queued_keys"])

        ingested = 0
        tokens_spent = 0
        per_juris: Counter = Counter()
        outcomes: Counter = Counter()
        child_seeded = 0
        blocked_by_bound: Counter = Counter()
        stop_reason = "frontier_drained"

        # EnrichmentService is stateless; build one instance and reuse it across
        # iterations rather than constructing a fresh object on every BFS hop.
        enrichment = EnrichmentService()

        # One provenance Analysis per authority corpus, reused across the run.
        # Every section of a given authority bootstraps into ONE corpus — the
        # provider's ``title`` is a constant, so every ``usc-*`` section lands in
        # the single "United States Code" corpus — so a crawl that ingests N
        # sections of an authority calls apply() on the SAME corpus N times.
        # Letting each call mint its own Analysis (apply()'s default when
        # ``analysis=None``) would leave N provenance rows on that one corpus;
        # instead we capture the Analysis the first apply creates and feed it back
        # into the rest, capping it at one per corpus (issue #2027).
        from opencontractserver.analyzer.models import Analysis

        apply_analyses: dict[int, Analysis] = {}

        while True:
            # Hard cap checks before dequeue so the summary is honest. On these
            # early stops we intentionally do NOT populate
            # blocked_by_bound["min_demand_or_depth"]: rows still queued when a cap
            # fires were simply not reached, and may be perfectly eligible (above
            # min_demand, within max_depth) — attributing them to a bound would be
            # a lie. The frontier_residual census (computed below for EVERY stop
            # reason) accounts for them, so the summary is still non-silent.
            if ingested >= max_authorities:
                stop_reason = "max_authorities"
                break
            # _sanitize_bounds (via _sanitize_token_budget) already mapped any
            # non-positive request to CRAWL_DEFAULT_TOKEN_BUDGET above, so
            # token_budget is always >= 1 here — there is no "unbounded"
            # sentinel on this capped path. Plain >= comparison is sufficient.
            if tokens_spent >= token_budget:
                stop_reason = "token_budget"
                break

            rows = AuthorityFrontierService.dequeue_queued(
                limit=1,
                max_depth=max_depth,
                min_demand=min_demand,
                canonical_keys=crawl_keys,
            )
            if not rows:
                # frontier_drained: dequeue returned nothing, so EVERY remaining
                # queued row failed the (min_demand AND max_depth) filters. Here —
                # and only here — is attributing the residual queued count to those
                # bounds correct (the early max_authorities / token_budget breaks
                # above leave their unreached-but-eligible rows to
                # frontier_residual instead). The single key is the UNION of the
                # two exclusions; it does not split each row by cause.
                #
                # Scope the count to THIS run's canonical keys. A global QUEUED
                # count would fold in rows from other concurrent corpus runs,
                # inflating this run's diagnostic with frontier noise it didn't
                # touch.
                blocked_by_bound["min_demand_or_depth"] = (
                    AuthorityFrontier.objects.filter(
                        discovery_state=C.DISCOVERY_STATE_QUEUED,
                        canonical_key__in=crawl_keys,
                    ).count()
                )
                stop_reason = "frontier_drained"
                break

            row = rows[0]

            # Per-jurisdiction cap: checked per-row (not a dequeue filter) so
            # high-demand rows in a capped jurisdiction don't starve the loop —
            # they get parked and the loop continues.
            jkey = row.jurisdiction or "unknown"
            if per_juris[jkey] >= per_jurisdiction_cap:
                blocked_by_bound[f"jurisdiction_cap:{jkey}"] += 1
                # Park at "deferred_cap" so dequeue_queued (which filters on
                # discovery_state="queued") cannot re-return this row this run —
                # the structural guarantee that the cap branch terminates.
                cls._park_for_cap(row)
                continue

            result = AuthorityDiscoveryService.discover_and_bootstrap(
                creator_id=creator_id,
                frontier_row=row,
                make_public=make_public,
                relink_async=True,
            )
            status = result["status"]
            outcomes[status] += 1
            log(
                "crawl %s -> %s (depth=%s)",
                row.canonical_key,
                status,
                row.depth,
            )

            if status != C.DISCOVERY_STATE_INGESTED:
                # discover_and_bootstrap already marked the row terminal.
                continue

            ingested += 1
            per_juris[jkey] += 1
            authority_corpus_id = result["corpus_id"]

            # Account for every ingested authority's tokens, regardless of depth.
            # Keeping this inside the `row.depth < max_depth` guard below would
            # let token_budget silently no-op for a max_depth=0 crawl (the guard
            # never runs, so tokens_spent stays 0 and the budget never fires).
            tokens_spent += cls._estimate_tokens(authority_corpus_id, user)

            # Re-extract the authority's OWN outbound citations and seed the
            # frontier at depth+1 — only when we haven't reached max_depth.
            if row.depth < max_depth:
                # Reuse this corpus's provenance Analysis across sections (see the
                # apply_analyses note above) so the BFS doesn't accumulate one
                # Analysis row per section on a shared authority corpus.
                apply_analysis = apply_analyses.get(authority_corpus_id)
                apply_res = enrichment.apply(
                    corpus_id=authority_corpus_id,
                    creator_id=creator_id,
                    types=[C.REF_LAW],
                    extra_tiers=[C.DETECTION_TIER_GRAMMAR],
                    analysis=apply_analysis,
                )
                if apply_analysis is None:
                    # First apply on this corpus created the provenance Analysis;
                    # cache it so the corpus's remaining sections reattach to it
                    # instead of each minting a fresh one.
                    new_analysis_id = apply_res.get("analysis_id")
                    if new_analysis_id is not None:
                        apply_analyses[authority_corpus_id] = Analysis.objects.get(
                            pk=new_analysis_id
                        )

                outbound = list(
                    CorpusReferenceService.for_corpus_by_source(
                        user, authority_corpus_id
                    )
                    .filter(
                        reference_type=C.REF_LAW,
                        resolution_status=C.STATUS_EXTERNAL,
                    )
                    .exclude(canonical_key=None)
                    .values_list("canonical_key", flat=True)
                    .distinct()
                )
                seeded = AuthorityFrontierService.seed_child_keys(row, outbound)
                child_seeded += seeded["child_created"]
                # Extend the run's scope with the depth+1 keys just seeded so
                # they become dequeue-eligible on subsequent iterations.
                # seed_child_keys always returns "queued_keys" (fail loud if not).
                crawl_keys.update(seeded["queued_keys"])
                log(
                    "  re-extract %s: %s outbound, %s new frontier rows "
                    "(refs_created=%s)",
                    authority_corpus_id,
                    len(outbound),
                    seeded["child_created"],
                    apply_res.get("references_created", 0),
                )

        residual = cls._state_census()

        summary = {
            "corpus_id": corpus_id,
            "stop_reason": stop_reason,
            "max_depth": max_depth,
            "min_demand": min_demand,
            "max_authorities": max_authorities,
            "per_jurisdiction_cap": per_jurisdiction_cap,
            "token_budget": token_budget,
            "tokens_spent_estimate": tokens_spent,
            "seed_created": seed["frontier_created"],
            "seed_updated": seed["frontier_updated"],
            "authorities_ingested": ingested,
            "children_seeded": child_seeded,
            "outcomes": dict(outcomes),
            "blocked_by_bound": dict(blocked_by_bound),
            "per_jurisdiction": dict(per_juris),
            "frontier_residual": residual,
        }
        log("crawl complete: %s", summary)
        return summary

    @classmethod
    def discover_selected(
        cls,
        *,
        creator_id: int,
        frontier_ids: list[int],
        make_public: bool = True,
        log=logger.info,
    ) -> dict:
        """Run discovery on a SPECIFIC set of frontier rows — depth 0, no recursion.

        Unlike :meth:`crawl`, this does NOT seed from the Wanted Authorities
        aggregation and does NOT seed children: it ingests exactly the rows whose
        ids are passed, in demand order, by looping
        :meth:`AuthorityDiscoveryService.discover_and_bootstrap` over them. This is
        the corpus-agnostic driver behind the global Authority Sources monitor's
        "run discovery on selected" action.

        Re-running a terminal row (``failed`` / ``unsupported`` / ``ingested``) is
        allowed and is the supported way to retry after a provider or
        ``AuthorityKeyEquivalence`` is added — ``discover_and_bootstrap`` is
        idempotent.

        Args:
            creator_id: PK of the user who will own discovered authority corpora.
            frontier_ids: ``AuthorityFrontier`` PKs to process.
            make_public: Publish discovered authority corpora (default True).
            log: Progress callable.

        Returns:
            Summary dict with keys ``requested``, ``processed``, ``not_found``,
            ``outcomes`` (a ``{status: count}`` census) and ``ingested``.
        """
        # De-dupe while preserving caller order; row fetch re-orders by demand.
        requested_ids = list(dict.fromkeys(frontier_ids))
        rows = list(
            AuthorityFrontier.objects.filter(id__in=requested_ids).order_by(
                "-mention_count", "canonical_key"
            )
        )
        found_ids = {r.id for r in rows}
        not_found = [i for i in requested_ids if i not in found_ids]
        if not_found:
            log("discover_selected: %s requested ids not found", len(not_found))

        outcomes: Counter = Counter()
        for row in rows:
            result = AuthorityDiscoveryService.discover_and_bootstrap(
                creator_id=creator_id,
                frontier_row=row,
                make_public=make_public,
                relink_async=True,
            )
            status = result["status"]
            outcomes[status] += 1
            log("discover_selected %s -> %s", row.canonical_key, status)

        summary = {
            "requested": len(requested_ids),
            "processed": len(rows),
            "not_found": len(not_found),
            "outcomes": dict(outcomes),
            "ingested": outcomes.get(C.DISCOVERY_STATE_INGESTED, 0),
        }
        log("discover_selected complete: %s", summary)
        return summary

    @classmethod
    def _park_for_cap(cls, row: AuthorityFrontier) -> None:
        """Park a jurisdiction-cap-blocked row at ``deferred_cap``.

        This prevents ``dequeue_queued`` (which filters on
        ``discovery_state="queued"``) from re-returning the same row in the
        current run, which is the structural guarantee that the per-jurisdiction
        cap branch terminates.
        """
        AuthorityFrontierService.mark(row, C.DISCOVERY_STATE_DEFERRED_CAP)

    @staticmethod
    def _estimate_tokens(corpus_id: int, user: User) -> int:
        """Rough token spend estimate: total authority-corpus text length / 4.

        Used only to check against ``token_budget`` — a conservative lower
        bound.  Returns 0 if the corpus has no text extracts yet (newly
        bootstrapped corpora may not have text files persisted in the same
        transaction).
        """
        from opencontractserver.corpuses.models import Corpus
        from opencontractserver.corpuses.services import CorpusDocumentService
        from opencontractserver.utils.files import read_field_file_text

        try:
            corpus = Corpus.objects.get(pk=corpus_id)
        except Corpus.DoesNotExist:
            return 0

        total = 0
        for doc in CorpusDocumentService.get_corpus_documents(user, corpus):
            try:
                total += len(read_field_file_text(doc.txt_extract_file) or "")
            except (OSError, ValueError, AttributeError):
                continue
        return total // 4

    @staticmethod
    def _state_census() -> dict:
        """Return a {discovery_state: count} census of ALL frontier rows.

        Used in the summary to satisfy the no-silent-truncation invariant:
        ``sum(frontier_residual.values()) == AuthorityFrontier.objects.count()``.
        """
        from django.db.models import Count

        return {
            row["discovery_state"]: row["n"]
            for row in AuthorityFrontier.objects.values("discovery_state").annotate(
                n=Count("id")
            )
        }

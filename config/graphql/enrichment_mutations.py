"""Generated strawberry GraphQL module (graphene migration).

Shape-generated from the graphene schema; stub functions marked PORT(...)
carry the ported business logic. See config/graphql_new/manifest.json.
"""

# mypy: disable-error-code="name-defined, valid-type, arg-type"
#   Code-generation artifacts of the strawberry schema bindings that
#   mypy's static pass cannot resolve, NOT real typing defects:
#     name-defined / valid-type — ``Annotated["XType", strawberry.lazy(...)]``
#       forward-reference strings + the runtime-generated ``*Connection``
#       types (``make_connection_types``).
#     arg-type — resolvers construct result types with ``to_global_id()``
#       (``str``) for ``strawberry.ID`` fields and return Django MODEL
#       instances where the field annotation names the strawberry type
#       (the graphene-django resolver contract). Both are correct at
#       runtime. Hand-written config/graphql/core/* stays fully checked.
# flake8: noqa: E501, F821 — generated strawberry schema module.
# E501: long GraphQL field/argument ``description=`` strings and the
# single-line generated resolver signatures (black cannot split string
# literals). F821: ``Annotated["XType", strawberry.lazy(...)]`` /
# ``cast("QuerySet", ...)`` forward-reference STRINGS that pyflakes
# resolves as names — the whole point of strawberry.lazy is to avoid the
# import (which would then be F401). Both are code-generation artifacts,
# not defects; hand-written modules (config/graphql/core/*, security.py,
# testing.py, filters.py, …) stay fully linted.

from __future__ import annotations

from typing import Annotated

import strawberry

from config.graphql._util import strip_unset
from config.graphql.core.auth import require_authenticated
from config.graphql.core.relay import (
    register_type,
)
from config.graphql.ratelimits import RateLimited, RateLimits, graphql_ratelimit
from opencontractserver.enrichment.services.enrichment_runs import (
    EnrichmentRunService,
)
from opencontractserver.utils.ids import from_global_id


@strawberry.input(
    name="RunEnrichmentOptionsInput",
    description="Optional tuning knobs forwarded to the enrichment / crawl analyzers.",
)
class RunEnrichmentOptionsInput:
    reference_types: list[str | None] | None = strawberry.field(
        name="referenceTypes",
        description="Restrict enrichment to these reference-type codes (e.g. 'LAW').",
        default=strawberry.UNSET,
    )
    use_llm_tier: bool | None = strawberry.field(
        name="useLlmTier",
        description="Enable the LLM detection tier for the enrichment analyzer.",
        default=False,
    )
    max_depth: int | None = strawberry.field(
        name="maxDepth",
        description="Maximum authority-to-authority BFS depth.",
        default=strawberry.UNSET,
    )
    min_demand: int | None = strawberry.field(
        name="minDemand",
        description="Skip frontier rows with mention_count below this floor.",
        default=strawberry.UNSET,
    )
    max_authorities: int | None = strawberry.field(
        name="maxAuthorities",
        description="Hard cap on authority-bootstrap calls per run.",
        default=strawberry.UNSET,
    )
    per_jurisdiction_cap: int | None = strawberry.field(
        name="perJurisdictionCap",
        description="Maximum ingests per jurisdiction code per run.",
        default=strawberry.UNSET,
    )
    token_budget: int | None = strawberry.field(
        name="tokenBudget",
        description="Approximate token budget for the crawl run.",
        default=strawberry.UNSET,
    )


@strawberry.type(
    name="RunCorpusEnrichmentMutation",
    description="Dispatch the enrichment and/or crawl analyzer on a corpus.\n\nThe caller must hold UPDATE on the corpus — both analyzers write\nreferences and/or publish authority documents into it.  At least one of\n``run_enrichment`` / ``run_crawl`` must be True.  On success every\ndispatched :class:`~opencontractserver.analyzer.models.Analysis` row is\nreturned; the rows are created synchronously even though the underlying\nCelery tasks are queued on transaction commit.",
)
class RunCorpusEnrichmentMutation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    analyses: None | (
        list[
            None
            | (Annotated[AnalysisType, strawberry.lazy("config.graphql.extract_types")])
        ]
    ) = strawberry.field(name="analyses", default=None)
    partial: bool | None = strawberry.field(
        name="partial",
        description="True when some requested jobs dispatched but others failed (e.g. enrichment started but the crawl could not be dispatched). Only meaningful when ``ok`` is True; lets callers surface the non-fatal ``message`` without coupling to its text.",
        default=None,
    )


register_type("RunCorpusEnrichmentMutation", RunCorpusEnrichmentMutation, model=None)


@strawberry.type(
    name="RunAuthorityDiscoveryMutation",
    description="Run authority discovery on a hand-picked set of ``AuthorityFrontier`` rows.\n\nThe corpus-agnostic counterpart to :class:`RunCorpusEnrichmentMutation`'s\ncrawl: instead of seeding + dequeuing the whole frontier under a corpus\n``Analysis``, this ingests *exactly* the selected rows (depth 0, no\nrecursion), so the global Authority Sources monitor can drain a chosen\nsubset of the queue.\n\n**Superuser-only.** The ``AuthorityFrontier`` is a global, system-managed\nqueue with no per-object permissions — mirroring the ``authorityFrontier``\nquery gate, there is no corpus to check ``UPDATE`` against. The work is\nenqueued fire-and-forget; the monitor reflects each row's ``discovery_state``\nas it transitions.",
)
class RunAuthorityDiscoveryMutation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    count: int | None = strawberry.field(name="count", default=None)


register_type(
    "RunAuthorityDiscoveryMutation", RunAuthorityDiscoveryMutation, model=None
)


def _mutate_RunCorpusEnrichmentMutation(
    payload_cls,
    root,
    info,
    corpus_id,
    run_enrichment=True,
    run_crawl=False,
    options=None,
):
    """PORT: config/graphql/enrichment_mutations.py:141

    Port of RunCorpusEnrichmentMutation.mutate
    """
    # @login_required — inlined because mutate stubs take ``payload_cls`` as
    # their first positional argument, which does not match core.auth's
    # ``(root, info, ...)`` calling convention. ``graphql_ratelimit`` is applied
    # to an inner function named ``mutate`` so the rate-limit cache group
    # (defaults to the decorated function's ``__name__``) stays "mutate",
    # exactly as in the graphene layer.
    require_authenticated(info)

    @graphql_ratelimit(rate=RateLimits.AI_ANALYSIS)
    def mutate(
        root,
        info,
        corpus_id,
        run_enrichment=True,
        run_crawl=False,
        options=None,
    ):
        user = info.context.user

        try:
            type_name, corpus_pk = from_global_id(corpus_id)
            # Validate the relay type prefix: ``from_global_id`` happily decodes
            # ``DocumentType:42`` and we must not let a non-Corpus pk flow into
            # ``start_document_analysis(corpus_pk=...)`` and rely solely on the
            # downstream visibility filter as a safety net.
            if type_name != "CorpusType" or not corpus_pk:
                raise ValueError("invalid corpus ID")
        except Exception:
            # Intentionally broad: ``from_global_id`` raises on non-base64 /
            # malformed relay ids (binascii/UnicodeDecodeError, ValueError), and
            # the explicit ``raise`` above covers a wrong type prefix. All map to
            # the same generic not-found/no-permission response so a caller cannot
            # distinguish "malformed id" from "exists but not visible" (IDOR).
            return payload_cls(
                ok=False,
                partial=False,
                message="Resource not found or you do not have permission.",
                analyses=[],
            )

        given = {
            field: value
            for field in EnrichmentRunService.CRAWL_BOUND_LIMITS
            if (value := getattr(options, field, None)) is not None
            and value is not strawberry.UNSET
        }
        result = EnrichmentRunService.start(
            user,
            corpus_pk,
            enrich=bool(run_enrichment),
            crawl=bool(run_crawl),
            use_llm=bool(getattr(options, "use_llm_tier", False) or False),
            reference_types=getattr(options, "reference_types", None) or (),
            crawl_bounds=given,
        )
        if result.value is None:
            return payload_cls(
                ok=False, partial=False, message=result.error, analyses=[]
            )
        analyses, missing = result.value
        return payload_cls(
            ok=True,
            partial=bool(missing),
            message=(
                "Enrichment started, but the authority crawl could not be dispatched: "
                f"{missing}"
                if missing
                else "SUCCESS"
            ),
            analyses=analyses,
        )

    return mutate(
        root,
        info,
        corpus_id,
        run_enrichment=run_enrichment,
        run_crawl=run_crawl,
        options=options,
    )


def m_run_corpus_enrichment(
    info: strawberry.Info,
    corpus_id: Annotated[
        strawberry.ID,
        strawberry.argument(
            name="corpusId", description="Global ID of the corpus to run on."
        ),
    ] = strawberry.UNSET,
    options: Annotated[
        RunEnrichmentOptionsInput | None,
        strawberry.argument(
            name="options",
            description="Optional tuning knobs for the dispatched analyzers.",
        ),
    ] = strawberry.UNSET,
    run_crawl: Annotated[
        bool | None,
        strawberry.argument(
            name="runCrawl",
            description="Dispatch the bounded authority-crawl analyzer.",
        ),
    ] = False,
    run_enrichment: Annotated[
        bool | None,
        strawberry.argument(
            name="runEnrichment",
            description="Dispatch the reference-enrichment analyzer.",
        ),
    ] = True,
) -> RunCorpusEnrichmentMutation | None:
    kwargs = strip_unset(
        {
            "corpus_id": corpus_id,
            "options": options,
            "run_crawl": run_crawl,
            "run_enrichment": run_enrichment,
        }
    )
    return _mutate_RunCorpusEnrichmentMutation(
        RunCorpusEnrichmentMutation, None, info, **kwargs
    )


def _mutate_RunAuthorityDiscoveryMutation(payload_cls, root, info, frontier_ids):
    """PORT: config/graphql/enrichment_mutations.py:389

    Port of RunAuthorityDiscoveryMutation.mutate
    """
    # @login_required — inlined (see _mutate_RunCorpusEnrichmentMutation).
    require_authenticated(info)
    pks: list[int] = []
    for gid in frontier_ids:
        try:
            pks.append(int(from_global_id(gid)[1]))
        except (ValueError, TypeError, IndexError):
            continue

    result = EnrichmentRunService.discover(info.context.user, pks)
    if result.value is None:
        return payload_cls(ok=False, message=result.error, count=0)
    plural = "y" if result.value == 1 else "ies"
    return payload_cls(
        ok=True,
        message=f"Discovery started for {result.value} authorit{plural}.",
        count=result.value,
    )


def m_run_authority_discovery(
    info: strawberry.Info,
    frontier_ids: Annotated[
        list[strawberry.ID],
        strawberry.argument(
            name="frontierIds",
            description="Global IDs of the AuthorityFrontier rows to run discovery on.",
        ),
    ] = strawberry.UNSET,
) -> RunAuthorityDiscoveryMutation | None:
    kwargs = strip_unset({"frontier_ids": frontier_ids})
    return _mutate_RunAuthorityDiscoveryMutation(
        RunAuthorityDiscoveryMutation, None, info, **kwargs
    )


MUTATION_FIELDS = {
    "run_corpus_enrichment": strawberry.field(
        resolver=m_run_corpus_enrichment,
        name="runCorpusEnrichment",
        description="Dispatch the enrichment and/or crawl analyzer on a corpus.\n\nThe caller must hold UPDATE on the corpus — both analyzers write\nreferences and/or publish authority documents into it.  At least one of\n``run_enrichment`` / ``run_crawl`` must be True.  On success every\ndispatched :class:`~opencontractserver.analyzer.models.Analysis` row is\nreturned; the rows are created synchronously even though the underlying\nCelery tasks are queued on transaction commit.",
    ),
    "run_authority_discovery": strawberry.field(
        resolver=m_run_authority_discovery,
        name="runAuthorityDiscovery",
        description="Run authority discovery on a hand-picked set of ``AuthorityFrontier`` rows.\n\nThe corpus-agnostic counterpart to :class:`RunCorpusEnrichmentMutation`'s\ncrawl: instead of seeding + dequeuing the whole frontier under a corpus\n``Analysis``, this ingests *exactly* the selected rows (depth 0, no\nrecursion), so the global Authority Sources monitor can drain a chosen\nsubset of the queue.\n\n**Superuser-only.** The ``AuthorityFrontier`` is a global, system-managed\nqueue with no per-object permissions — mirroring the ``authorityFrontier``\nquery gate, there is no corpus to check ``UPDATE`` against. The work is\nenqueued fire-and-forget; the monitor reflects each row's ``discovery_state``\nas it transitions.",
        extensions=[RateLimited("ADMIN_OPERATION")],
    ),
}

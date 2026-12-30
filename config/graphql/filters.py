#  Copyright (C) 2022  John Scrudato
#  License: MIT

from __future__ import annotations

from typing import Any

import django_filters
from django.contrib.auth import get_user_model
from django.db.models import Exists, Model, OuterRef, Q, QuerySet
from django_filters import OrderingFilter
from django_filters import rest_framework as filters

from config.graphql.core.filtering import visible_rows
from config.graphql.custom_resolvers import document_scope_corpus_id
from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.analyzer.models import Analysis, Analyzer, GremlinEngine
from opencontractserver.annotations.models import (
    Annotation,
    AnnotationLabel,
    AuthorityFrontier,
    AuthorityKeyEquivalence,
    AuthorityNamespace,
    LabelSet,
    Relationship,
)
from opencontractserver.badges.models import Badge, UserBadge
from opencontractserver.constants.annotations import MANUAL_ANNOTATION_SENTINEL
from opencontractserver.constants.document_processing import MARKDOWN_MIME_TYPE
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ModerationAction,
)
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
    CorpusCategory,
    CorpusGroup,
)
from opencontractserver.documents.models import Document, DocumentRelationship
from opencontractserver.enrichment.services.authority_namespace_service import (
    authority_namespace_search_q,
)
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.shared.services.authorization.corpuses import readable_paths
from opencontractserver.shared.services.base import BaseService
from opencontractserver.users.models import Assignment, UserExport
from opencontractserver.utils.ids import from_global_id

User = get_user_model()


def named_analyses(user: Any, ids: str) -> QuerySet:
    """The analyses among ``ids``, separated by commas, that ``user`` may see.

    A row does not tell which private analysis made it, so neither may a filter.
    """
    pks = [
        int(from_global_id(value)[1])
        for value in ids.split(",")
        if value and value != MANUAL_ANNOTATION_SENTINEL
    ]
    return BaseService.filter_visible(Analysis, user).filter(pk__in=pks)


def made_by_analyses(user: Any, ids: str) -> Q:
    """Annotations of these analyses, and with the sentinel those that people made."""
    matches = Q(analysis__in=named_analyses(user, ids))
    if MANUAL_ANNOTATION_SENTINEL in ids.split(","):
        matches |= Q(analysis__isnull=True)
    return matches


def labelled_from_set(user: Any, label_set_id: str) -> Q:
    """Annotations with a label of this set, if ``user`` may see the set."""
    named = BaseService.filter_visible(LabelSet, user).filter(
        pk=from_global_id(label_set_id)[1]
    )
    return Q(annotation_label__included_in_labelset__in=named)


class TextInFilter(django_filters.BaseInFilter, django_filters.CharFilter):
    """A filter that takes a list of texts."""


class GremlinEngineFilter(django_filters.FilterSet):
    class Meta:
        model = GremlinEngine
        fields = {"url": ["exact"]}


class AnalyzerFilter(django_filters.FilterSet):
    analyzer_id = filters.CharFilter(method="filter_by_analyzer_id")

    def filter_by_analyzer_id(
        self, queryset: QuerySet, name: str, value: Any
    ) -> QuerySet:
        return queryset.filter(id=value)

    hosted_by_gremlin_engine_id = filters.CharFilter(
        method="filter_by_host_gremlin_engine"
    )

    used_in_analysis_ids = filters.CharFilter(method="filter_by_used_in_analysis_ids")

    def filter_by_used_in_analysis_ids(
        self, queryset: QuerySet, name: str, value: Any
    ) -> QuerySet:
        analysis_pks = [
            int(from_global_id(value)[1])
            for value in list(filter(lambda raw_id: len(raw_id) > 0, value.split(",")))
        ]
        analyses = visible_rows(self, Analysis).filter(pk__in=analysis_pks)
        return queryset.filter(pk__in=analyses.values("analyzer_id"))

    def filter_by_host_gremlin_engine(
        self, queryset: QuerySet, name: str, value: Any
    ) -> QuerySet:
        engines = visible_rows(self, GremlinEngine).filter(pk=from_global_id(value)[1])
        return queryset.filter(host_gremlin__in=engines)

    class Meta:
        model = Analyzer
        fields = {
            "id": ["contains", "exact"],
            "description": ["contains"],
            "disabled": ["exact"],
        }


class AnalysisFilter(django_filters.FilterSet):
    #####################################################################
    # Filter by analyses that have received callbacks
    received_callback_results = filters.BooleanFilter(
        method="filter_by_received_callback_results"
    )

    def filter_by_received_callback_results(
        self, queryset: QuerySet, name: str, value: Any
    ) -> QuerySet:
        return queryset.filter(received_callback_file__isnull=value)

    ######################################################################
    # Filter by the corpus the analysis was performed on
    analyzed_corpus_id = filters.CharFilter(method="filter_by_analyzed_corpus_id")

    def filter_by_analyzed_corpus_id(
        self, queryset: QuerySet, name: str, value: Any
    ) -> QuerySet:
        corpus_pk = from_global_id(value)[1]
        return queryset.filter(analyzed_corpus_id=corpus_pk)

    #####################################################################
    # Filter to analyses that include a certain document
    analyzed_document_id = filters.CharFilter(method="filter_by_analyzed_document_id")

    def filter_by_analyzed_document_id(
        self, queryset: QuerySet, name: str, value: Any
    ) -> QuerySet:
        doc_pk = from_global_id(value)[1]
        # A corpus shows its documents to its readers.
        user = getattr(self.request, "user", None)
        filed = readable_paths(user, OuterRef("analyzed_corpus_id"))
        return queryset.filter(
            Exists(visible_rows(self, Document).filter(pk=doc_pk))
            | Exists(filed.filter(document_id=doc_pk)),
            analyzed_documents=doc_pk,
        )

    #####################################################################
    # Text Search
    search_text = django_filters.CharFilter(method="filter_by_search_text")

    def filter_by_search_text(
        self, queryset: QuerySet, name: str, value: Any
    ) -> QuerySet:
        analyzers = visible_rows(self, Analyzer).filter(
            Q(description__icontains=value) | Q(manifest__metadata__id__icontains=value)
        )
        return queryset.filter(analyzer__in=analyzers)

    #####################################################################
    # Filter by the tasks that analyzers run
    analyzer__task_name__in = TextInFilter(method="filter_by_task_names")

    def filter_by_task_names(
        self, queryset: QuerySet, name: str, value: Any
    ) -> QuerySet:
        return queryset.filter(
            analyzer__in=visible_rows(self, Analyzer).filter(task_name__in=value)
        )

    class Meta:
        model = Analysis
        fields = {
            "analyzed_corpus": ["isnull"],
            "analysis_started": ["gte", "lte"],
            "analysis_completed": ["gte", "lte"],
            "status": ["exact"],
        }


class AuthorityFrontierFilter(django_filters.FilterSet):
    """Facets for the global authority-sources monitor (superuser-only).

    Gating + default ordering live on ``AuthorityFrontierNode.get_queryset``;
    this only declares the filterable facets.

    ``discovery_state`` and ``authority_type`` are declared as explicit
    ``CharFilter``s rather than via ``Meta.fields`` on purpose: both model
    fields carry ``choices``, so django-filter would otherwise auto-generate
    *enum*-typed GraphQL args (``AnnotationsAuthorityFrontier…Choices``). The
    monitor's summary chips carry the RAW values (``"queued"``, ``"statute"``)
    straight from ``authorityFrontierStats.byState``, so plain ``String`` args
    keep the filter and the chips speaking the same language (and avoid the
    enum-name/value mismatch class of bug).
    """

    # Single state, or a comma-separated set (chips are single-select in v1,
    # but the CSV form keeps the door open without a schema change).
    discovery_state = filters.CharFilter(method="filter_by_states")
    authority_type = filters.CharFilter(
        field_name="authority_type", lookup_expr="exact"
    )
    # Free-text over the citation key / authority prefix.
    search = filters.CharFilter(method="filter_by_search")

    def filter_by_states(self, queryset: QuerySet, name: str, value: Any) -> QuerySet:
        states = [s.strip() for s in (value or "").split(",") if s.strip()]
        return queryset.filter(discovery_state__in=states) if states else queryset

    def filter_by_search(self, queryset: QuerySet, name: str, value: Any) -> QuerySet:
        return queryset.filter(
            Q(canonical_key__icontains=value) | Q(authority__icontains=value)
        )

    class Meta:
        model = AuthorityFrontier
        # jurisdiction / provider / authority are plain CharFields (no choices)
        # → plain String args.
        fields = {
            "jurisdiction": ["exact"],
            "provider": ["exact"],
            "authority": ["exact"],
        }


class AuthorityKeyEquivalenceFilter(django_filters.FilterSet):
    """Facets for the runtime authority-mappings panel (superuser-only).

    Gating + default ordering live on ``AuthorityKeyEquivalenceNode.get_queryset``.
    ``source`` is an explicit ``CharFilter`` (not via ``Meta.fields``) for the
    same reason as ``AuthorityFrontierFilter.authority_type``: the model field
    carries ``choices``, so a ``Meta.fields`` entry would auto-generate an
    *enum*-typed GraphQL arg, while the panel's chips carry the RAW source value
    (``"baseline"``, ``"manual"``) — a plain ``String`` arg keeps them aligned.
    """

    source = filters.CharFilter(field_name="source", lookup_expr="exact")
    # Free-text over either side of the equivalence.
    search = filters.CharFilter(method="filter_by_search")

    def filter_by_search(self, queryset: QuerySet, name: str, value: Any) -> QuerySet:
        return queryset.filter(
            Q(from_key__icontains=value) | Q(to_key__icontains=value)
        )

    class Meta:
        model = AuthorityKeyEquivalence
        fields: dict = {}


class AuthorityNamespaceFilter(django_filters.FilterSet):
    """Facets for the Authority Console registry tab (superuser-only).

    Gating + default ordering live on ``AuthorityNamespaceNode.get_queryset``.
    ``authority_type`` carries model ``choices`` so — like
    ``AuthorityFrontierFilter.authority_type`` — it is an explicit String
    ``CharFilter`` (not via ``Meta.fields``) to keep a plain ``String`` arg that
    matches the raw chip values from ``authorityNamespaceStats`` rather than an
    auto-generated enum. ``scope`` maps the ``"global"`` / ``"corpus"`` chip
    value onto the ``is_global`` boolean.
    """

    jurisdiction = filters.CharFilter(field_name="jurisdiction", lookup_expr="exact")
    authority_type = filters.CharFilter(
        field_name="authority_type", lookup_expr="exact"
    )
    scope = filters.CharFilter(method="filter_by_scope")
    # Free-text over prefix / display name / aliases.
    search = filters.CharFilter(method="filter_by_search")

    def filter_by_scope(self, queryset: QuerySet, name: str, value: Any) -> QuerySet:
        v = (value or "").strip().lower()
        if v == "global":
            return queryset.filter(is_global=True)
        if v == "corpus":
            return queryset.filter(is_global=False)
        return queryset

    def filter_by_search(self, queryset: QuerySet, name: str, value: Any) -> QuerySet:
        # Shared predicate with AuthorityNamespaceService.stats() so chip counts
        # can never desync from the list rows the same search returns.
        return queryset.filter(authority_namespace_search_q(value))

    class Meta:
        model = AuthorityNamespace
        fields: dict = {}


class OwnershipScopeFilterMixin(django_filters.FilterSet):
    """Reusable ``mine`` / ``is_public`` / ``shared_with_me`` scope filters.

    Applies to any ``BaseOCModel``-derived model carrying ``creator`` and
    ``is_public``. The base queryset is expected to be already restricted to
    the objects visible to the requesting user (via the owning resolver's
    service / manager call), so these flags only need to narrow that
    already-visible set — they never widen it.

    Contract: each flag is treated as opt-in only. Passing ``False`` is a
    no-op (returns the unfiltered queryset) — these methods do NOT invert
    the filter. Callers send at most one flag per request; combining flags is
    undefined and intentionally not supported. Treating ``False`` as a no-op
    (rather than raising) keeps the GraphQL surface forgiving for older
    clients that may serialize defaults explicitly.

    NOTE: this mixin must itself subclass ``FilterSet``. django-filter's
    metaclass collects inherited filters only from bases that already carry a
    ``declared_filters`` mapping, and that attribute is set *by* the
    metaclass — a plain (non-``FilterSet``) mixin would contribute zero
    filters, silently turning every flag below into a no-op.
    """

    mine = filters.BooleanFilter(method="mine_method")
    is_public = filters.BooleanFilter(method="is_public_method")
    shared_with_me = filters.BooleanFilter(method="shared_with_me_method")

    def mine_method(self, queryset: QuerySet, name: str, value: Any) -> QuerySet:
        if not value:
            return queryset
        user = getattr(self.request, "user", None)
        if user is None or not user.is_authenticated:
            return queryset.none()
        return queryset.filter(creator=user)

    def is_public_method(self, queryset: QuerySet, name: str, value: Any) -> QuerySet:
        if not value:
            return queryset
        return queryset.filter(is_public=True)

    def shared_with_me_method(
        self, queryset: QuerySet, name: str, value: Any
    ) -> QuerySet:
        if not value:
            return queryset
        user = getattr(self.request, "user", None)
        if user is None or not user.is_authenticated:
            return queryset.none()
        # "Shared" = visible to me, but neither created by me nor public.
        return queryset.exclude(creator=user).exclude(is_public=True)


class CorpusFilter(OwnershipScopeFilterMixin, django_filters.FilterSet):
    text_search = filters.CharFilter(method="text_search_method")

    def text_search_method(self, queryset: QuerySet, name: str, value: Any) -> QuerySet:
        # icontains (ILIKE), not contains (LIKE): a search box must match
        # regardless of case — a lowercase "merger" has to find a
        # Title-Cased "Merger Agreements" corpus.
        return queryset.filter(
            Q(description__icontains=value) | Q(title__icontains=value)
        )

    # Override Meta's auto-generated ``title_Contains`` GraphQL argument so it
    # uses ``icontains`` (ILIKE) rather than the default ``contains`` (LIKE).
    # Without this override a client querying ``title_Contains: "merger"``
    # would silently get zero results for a Title-Cased "Merger Agreement"
    # corpus — same root cause as the original Discover-search bug.
    title__contains = filters.CharFilter(field_name="title", lookup_expr="icontains")

    uses_labelset_id = filters.CharFilter(method="uses_labelset_id_method")

    def uses_labelset_id_method(
        self, queryset: QuerySet, name: str, value: Any
    ) -> QuerySet:
        django_pk = from_global_id(value)[1]
        return queryset.filter(
            label_set__in=visible_rows(self, LabelSet).filter(pk=django_pk)
        )

    categories = django_filters.ModelMultipleChoiceFilter(
        queryset=CorpusCategory.objects.all(),
        field_name="categories",
    )

    # The Corpuses view's tab filters (``mine`` / ``isPublic`` /
    # ``sharedWithMe``) come from ``OwnershipScopeFilterMixin`` above — the
    # base queryset is already restricted to the corpuses visible to the
    # requesting user (via Corpus.objects.visible_to_user(user) in the
    # resolver), so those flags only narrow that visible set.

    # Ordering surface for the Corpuses list view.  ``order_by`` (GraphQL
    # arg ``orderBy``) is the canonical user-facing knob — tuple-mapped to
    # the underlying column so the GraphQL surface (``top`` / ``-top``)
    # stays decoupled from the schema (``score``).  ``score`` is the
    # denormalized column maintained by signal handlers on ``CorpusVote``
    # save/delete, so ORDER BY score has the supporting db_index and runs
    # without a JOIN-and-aggregate per page.
    #
    # SECURITY NOTE: when the user opts into score sorting we exclude
    # personal corpuses (the per-user "My Documents" corpus is never
    # interesting to rank against shared content).  The exclusion lives in
    # ``filter_queryset`` rather than the OrderingFilter method so it
    # composes cleanly with the tab filters above.
    order_by = OrderingFilter(
        fields=(
            ("score", "top"),
            ("created", "created"),
            ("modified", "modified"),
            ("title", "title"),
        )
    )

    def filter_queryset(self, queryset: QuerySet) -> QuerySet:
        qs = super().filter_queryset(queryset)
        # Personal corpuses are private singletons — they should not
        # surface when the user is browsing shared/public content via a
        # Top sort (ranking a single-user "My Documents" corpus against
        # cross-user content is meaningless).  We scope the exclusion to
        # the discovery surface only: when ``mine`` is explicitly True
        # the user is on the "My Corpuses" tab and wants to see THEIR
        # corpora — including the personal one — sorted by score.
        # Otherwise (mine unset, isPublic=True, sharedWithMe=True, etc.)
        # the personal corpus would be cross-ranked against other users'
        # content and should drop out.
        #
        # graphene-django translates the GraphQL camelCase ``orderBy``
        # argument to the snake_case ``order_by`` filter name before it
        # reaches ``self.data``, so we only need to inspect the
        # snake_case key.  ``self.data`` carries the raw alias ("top" /
        # "-top"); OrderingFilter doesn't mutate it in place when it
        # cleans the queryset.
        if self.data.get("order_by") in ("top", "-top") and not self.data.get("mine"):
            qs = qs.exclude(is_personal=True)
        return qs

    class Meta:
        model = Corpus
        fields = {
            "description": ["exact", "contains"],
            "id": ["exact"],
            # ``title`` is intentionally absent here — its ``contains`` lookup
            # is provided by the explicit ``title__contains`` filter above so
            # the generated ``title_Contains`` GraphQL argument is ILIKE.
        }


class CorpusCategoryFilter(django_filters.FilterSet):
    """Filter for CorpusCategory."""

    class Meta:
        model = CorpusCategory
        fields = {
            "name": ["exact", "contains"],
            "description": ["contains"],
        }


class CorpusActionFilter(django_filters.FilterSet):
    # Reading an action does not make readable what it runs.
    analyzer__id = django_filters.CharFilter(method="filter_by_what_it_runs")
    fieldset__id = django_filters.NumberFilter(method="filter_by_what_it_runs")
    agent_config__id = django_filters.NumberFilter(method="filter_by_what_it_runs")

    def filter_by_what_it_runs(
        self, queryset: QuerySet, name: str, value: Any
    ) -> QuerySet:
        relation = name.removesuffix("__id")
        runs: dict[str, type[Model]] = {
            "analyzer": Analyzer,
            "fieldset": Fieldset,
            "agent_config": AgentConfiguration,
        }
        shown = visible_rows(self, runs[relation]).filter(pk=value)
        return queryset.filter(**{f"{relation}__in": shown})

    class Meta:
        model = CorpusAction
        fields = {
            "id": ["exact"],
            "name": ["exact", "icontains", "istartswith"],
            "corpus__id": ["exact"],
            "trigger": ["exact"],
            "creator__id": ["exact"],
            "source_template__id": ["exact"],
        }


class CorpusGroupFilter(OwnershipScopeFilterMixin, django_filters.FilterSet):
    """Filter for CorpusGroup (issue #2141).

    Inherits the full ownership-scope trio from the mixin, but only ``mine``
    is wired into ``q_corpus_groups``' ``filter_args``
    (``config/graphql/corpus_queries.py``), so only ``mine`` reaches the
    GraphQL schema. The Corpus Groups management view scopes to the groups a
    user owns; ``is_public`` / ``shared_with_me`` have no consumer yet and are
    deliberately not shipped as unused arguments. Wiring either one later is a
    one-line ``filter_args`` addition plus a strawberry argument — no change
    here.
    """

    class Meta:
        model = CorpusGroup
        fields: list[str] = []


class AnnotationFilter(django_filters.FilterSet):
    uses_label_from_labelset_id = django_filters.CharFilter(
        method="filter_by_label_from_labelset_id"
    )

    def filter_by_label_from_labelset_id(
        self, queryset: QuerySet, name: str, value: Any
    ) -> QuerySet:
        return queryset.filter(
            labelled_from_set(getattr(self.request, "user", None), value)
        )

    created_by_analysis_ids = django_filters.CharFilter(
        method="filter_by_created_by_analysis_ids"
    )

    def filter_by_created_by_analysis_ids(
        self, queryset: QuerySet, name: str, value: Any
    ) -> QuerySet:
        return queryset.filter(
            made_by_analyses(getattr(self.request, "user", None), value)
        )

    created_with_analyzer_id = django_filters.CharFilter(
        method="filter_by_created_with_analyzer_id"
    )

    def filter_by_created_with_analyzer_id(
        self, queryset: QuerySet, name: str, value: Any
    ) -> QuerySet:
        analyzer_ids = value.split(",")
        matches = Q(
            analysis__analyzer__in=visible_rows(self, Analyzer).filter(
                pk__in=analyzer_ids
            )
        )
        if MANUAL_ANNOTATION_SENTINEL in analyzer_ids:
            matches |= Q(analysis__isnull=True)
        return queryset.filter(matches)

    order_by = OrderingFilter(fields=(("modified", "modified"),))

    class Meta:
        model = Annotation
        fields = {
            "raw_text": ["contains"],
            "annotation_label_id": ["exact"],
            "annotation_label__text": ["exact", "contains"],
            "annotation_label__description": ["contains"],
            "annotation_label__label_type": ["exact"],
            "analysis": ["isnull"],
            "document_id": ["exact"],
            "corpus_id": ["exact"],
            "structural": ["exact"],
        }


class LabelFilter(django_filters.FilterSet):
    used_in_labelset_id = django_filters.CharFilter(method="filter_by_labelset_id")
    used_in_labelset_for_corpus_id = django_filters.CharFilter(
        method="filter_by_used_in_labelset_for_corpus_id"
    )
    used_in_analysis_ids = django_filters.CharFilter(
        method="filter_by_used_in_analysis_ids"
    )

    def filter_by_used_in_analysis_ids(
        self, queryset: QuerySet, name: str, value: Any
    ) -> QuerySet:
        analysis_pks = [from_global_id(value)[1] for value in value.split(",")]
        analyses = visible_rows(self, Analysis).filter(pk__in=analysis_pks)
        analyzers = visible_rows(self, Analyzer).filter(
            pk__in=analyses.values("analyzer_id")
        )
        return queryset.filter(analyzer__in=analyzers)

    def filter_by_labelset_id(
        self, queryset: QuerySet, name: str, value: Any
    ) -> QuerySet:
        django_pk = from_global_id(value)[1]
        return queryset.filter(
            included_in_labelset__in=visible_rows(self, LabelSet).filter(pk=django_pk)
        )

    def filter_by_used_in_labelset_for_corpus_id(
        self, queryset: QuerySet, name: str, value: Any
    ) -> QuerySet:
        corpus = visible_rows(self, Corpus).filter(pk=from_global_id(value)[1])
        return queryset.filter(included_in_labelset__in=corpus.values("label_set_id"))

    class Meta:
        model = AnnotationLabel
        fields = {
            "description": ["contains"],
            "text": ["exact", "contains"],
            "label_type": ["exact"],
        }


class LabelsetFilter(django_filters.FilterSet):
    text_search = filters.CharFilter(method="text_search_method")

    def text_search_method(self, queryset: QuerySet, name: str, value: Any) -> QuerySet:
        # icontains (ILIKE), not contains (LIKE): match a Title-Cased labelset
        # from a lowercase search box. Mirrors CorpusFilter.text_search_method.
        return queryset.filter(
            Q(description__icontains=value) | Q(title__icontains=value)
        )

    # Override Meta's auto-generated ``title_Contains`` GraphQL argument so it
    # backs to ``icontains`` (ILIKE) rather than ``contains`` (LIKE). The
    # attribute is intentionally named ``title__contains`` so the GraphQL wire
    # name stays ``title_Contains`` and clients keep working unchanged — same
    # pattern as ConversationFilter.
    title__contains = filters.CharFilter(field_name="title", lookup_expr="icontains")

    labelset_id = filters.CharFilter(method="labelset_id_method")

    def labelset_id_method(self, queryset: QuerySet, name: str, value: Any) -> QuerySet:
        django_pk = from_global_id(value)[1]
        return queryset.filter(id=django_pk)

    class Meta:
        model = LabelSet
        fields = {
            "id": ["exact"],
            "description": ["contains"],
            # ``title`` is intentionally absent here — its ``contains`` lookup is
            # provided by the explicit ``title__contains`` filter above so the
            # GraphQL ``title_Contains`` argument is ILIKE, not LIKE.
            "title": ["exact"],
        }


class RelationshipFilter(django_filters.FilterSet):
    # Old-style filter when relationships let you cross documents. Think this creates too taxing a query on the
    # Database. If we need document-level relationships, we can create a new model for that.
    # document_id = django_filters.CharFilter(method='filter_document_id')
    # def filter_document_id(self, queryset, name, value):
    #     document_pk = from_global_id(value)[1]
    #     return queryset.filter((Q(creator=self.request.user) | Q(is_public=True)) &
    #                            (Q(source_annotations__source_node_in_relationship__document_id=document_pk) |
    #                             Q(target_annotations__source_node_in_relationship__document_id=document_pk)))

    class Meta:
        model = Relationship
        fields = {
            "relationship_label": ["exact"],
            "corpus_id": ["exact"],
            "document_id": ["exact"],
        }


class AssignmentFilter(django_filters.FilterSet):
    document_id = django_filters.CharFilter(method="filter_document_id")

    def filter_document_id(self, queryset: QuerySet, name: str, value: Any) -> QuerySet:
        django_pk = from_global_id(value)[1]
        return queryset.filter(
            document__in=visible_rows(self, Document).filter(pk=django_pk)
        )

    class Meta:
        model = Assignment
        # No emails: they are for the person alone, and a match would confirm one.
        fields: dict = {}


class ExportFilter(django_filters.FilterSet):
    # This uses the django-filters ordering capabilities. Following filters available:
    #   1) created (earliest to latest)
    #   2) -created (latest to earliest)
    #   3) started (earliest to latest)
    #   4) -started (latest to earliest)
    #   5) finished (earliest to latest)
    #   6) -finished (latest to earliest)

    order_by_created = django_filters.OrderingFilter(
        # tuple-mapping retains order
        fields=(("created", "created"),)
    )

    order_by_started = django_filters.OrderingFilter(
        # tuple-mapping retains order
        fields=(("started", "started"),)
    )

    order_by_finished = django_filters.OrderingFilter(
        # tuple-mapping retains order
        fields=(("finished", "finished"),)
    )

    class Meta:
        model = UserExport
        fields = {
            "name": ["contains"],
            "id": ["exact"],
            "created": ["lte"],
            "started": ["lte"],
            "finished": ["lte"],
        }


class DocumentFilter(django_filters.FilterSet):
    company_search = filters.CharFilter(method="company_name_search")
    has_pdf = filters.BooleanFilter(method="has_pdf_search")
    has_annotations_with_ids = filters.CharFilter(
        method="handle_has_annotations_with_ids"
    )
    in_corpus_with_id = filters.CharFilter(method="in_corpus")
    in_folder_id = filters.CharFilter(method="in_folder")
    has_label_with_title = filters.CharFilter(method="has_label_title")
    has_label_with_id = filters.CharFilter(method="has_label_id")
    text_search = filters.CharFilter(method="naive_text_search")
    include_caml = filters.BooleanFilter(method="handle_include_caml")

    def _visible_annotations(self) -> QuerySet:
        rows = visible_rows(self, Annotation)
        corpus = self.data.get("in_corpus_with_id")
        if corpus:
            corpus_pk = document_scope_corpus_id(corpus)
            if corpus_pk is None:
                return rows.none()
            rows = rows.filter(corpus_id=corpus_pk)
        return rows

    def handle_has_annotations_with_ids(
        self, queryset: QuerySet, name: str, value: Any
    ) -> QuerySet:
        annotation_pks = [from_global_id(val)[1] for val in value.split(",")]
        matches = self._visible_annotations().filter(pk__in=annotation_pks)
        return queryset.filter(pk__in=matches.values("document_id"))

    def filter_queryset(self, queryset: QuerySet) -> QuerySet:
        qs = super().filter_queryset(queryset)
        # When filtering by corpus, exclude CAML/markdown files by default.
        # Corpus views pass includeCaml=true to show them; extractors and
        # analyzers omit the flag so CAML articles stay out of pipelines.
        #
        # Note: self.data values are Python-typed (bool, not str) because
        # graphene-django deserializes GraphQL arguments before populating
        # the filterset. The falsy check on include_caml is therefore safe.
        if self.data.get("in_corpus_with_id") and not self.data.get("include_caml"):
            qs = qs.exclude(file_type=MARKDOWN_MIME_TYPE)
        # A corpus's shared memory is shown in its Memory tab, not as a
        # document. Listed here, its owner could delete it by accident.
        return qs.filter(memory_for_corpus__isnull=True)

    def handle_include_caml(
        self, queryset: QuerySet, name: str, value: Any
    ) -> QuerySet:
        # Intentional no-op: the actual CAML exclusion lives in
        # filter_queryset() which checks both in_corpus_with_id and
        # include_caml together.  Passing includeCaml=false without a
        # corpus filter has no effect because CAML exclusion only
        # applies to corpus-scoped queries.
        return queryset

    def naive_text_search(self, queryset: QuerySet, name: str, value: Any) -> QuerySet:
        return queryset.filter(Q(description__contains=value))

    def has_pdf_search(self, queryset: QuerySet, name: str, value: Any) -> QuerySet:
        # Filter to analyzed docs only (has meta_data value)
        if value:
            return queryset.exclude(Q(pdf_file="") | Q(pdf_file__exact=None))
        # Filter to un-analyzed docs only (has no meta_data value)
        else:
            return queryset.filter(Q(pdf_file="") | Q(pdf_file__exact=None))

    def in_corpus(self, queryset: QuerySet, name: str, value: Any) -> QuerySet:
        """
        Filter documents by corpus membership via DocumentPath.
        """
        corpus_pk = document_scope_corpus_id(value)
        if corpus_pk is None:
            return queryset.none()
        doc_ids = readable_paths(getattr(self.request, "user", None), corpus_pk).values(
            "document_id"
        )

        return queryset.filter(id__in=doc_ids)

    def in_folder(self, queryset: QuerySet, name: str, value: Any) -> QuerySet:
        """
        Filter documents by folder assignment — descendant-aware.

        Uses DocumentPath as the source of truth for folder assignments.

        Special handling: value="__root__" means "no folder selected" and
        applies no folder filter at all — the corpus-scoping ``in_corpus``
        filter alone defines the set, so the default corpus view shows every
        document in the corpus. (A corpus whose documents are all nested in
        sub-folders would otherwise render an empty "root" view.) ``"__root__"``
        is only meaningful when paired with ``inCorpusWithId``; called alone
        it would otherwise yield every visible document, so the absence of a
        corpus context returns no documents.

        Any other value is a folder global id; the filter returns documents in
        that folder *and all of its descendant folders*. Without this, a
        filer/form-type folder that only contains sub-folders surfaces no
        documents even though documents are nested beneath it.

        When the request also supplies ``inCorpusWithId``, the folder must
        belong to that corpus — otherwise the filter returns no documents
        (rather than silently falling through to a cross-corpus intersection).
        The ``"in_corpus_with_id"`` key must stay in sync with the sibling
        ``in_corpus_with_id`` filter field declaration; if that field is ever
        renamed, this cross-corpus guard silently stops enforcing.
        """
        from opencontractserver.corpuses.models import CorpusFolder
        from opencontractserver.documents.models import DocumentPath

        if value == "__root__":
            if not self.data.get("in_corpus_with_id"):
                return queryset.none()
            return queryset

        # A malformed global id (wrong type, empty, non-numeric) must not
        # surface as a 500 — treat it the same as a missing folder.
        try:
            folder_pk = int(from_global_id(value)[1])
        except (ValueError, TypeError, IndexError):
            return queryset.none()

        folder_lookup = {"pk": folder_pk}
        corpus_value = self.data.get("in_corpus_with_id")
        if corpus_value:
            try:
                folder_lookup["corpus_id"] = int(from_global_id(corpus_value)[1])
            except (ValueError, TypeError, IndexError):
                return queryset.none()
        folder = visible_rows(self, CorpusFolder).filter(**folder_lookup).first()
        if folder is None:
            return queryset.none()

        # ``get_descendant_folders`` includes the folder itself, so this
        # covers documents directly in the folder and in every sub-folder.
        # Scope the path lookup to ``folder.corpus_id`` so the subquery is
        # self-contained and not implicitly reliant on ``in_corpus`` having
        # already filtered the queryset.
        doc_ids = DocumentPath.objects.live(
            folder__in=folder.get_descendant_folders(), corpus_id=folder.corpus_id
        ).values_list("document_id", flat=True)
        return queryset.filter(id__in=doc_ids)

    def has_label_title(self, queryset: QuerySet, name: str, value: Any) -> QuerySet:
        matches = self._visible_annotations().filter(
            annotation_label__text__contains=value
        )
        return queryset.filter(pk__in=matches.values("document_id"))

    def has_label_id(self, queryset: QuerySet, name: str, value: Any) -> QuerySet:
        matches = self._visible_annotations().filter(
            annotation_label_id=from_global_id(value)[1]
        )
        return queryset.filter(pk__in=matches.values("document_id"))

    class Meta:
        model = Document
        fields = {
            "description": ["exact", "contains"],
            "id": ["exact"],
            "title": ["exact", "contains"],
        }


class FieldsetFilter(django_filters.FilterSet):
    class Meta:
        model = Fieldset
        fields = {
            "name": ["exact", "contains"],
            "description": ["contains"],
        }


class ColumnFilter(django_filters.FilterSet):
    class Meta:
        model = Column
        fields = {
            "query": ["contains"],
            "match_text": ["contains"],
            "output_type": ["exact"],
            "limit_to_label": ["exact"],
        }


class ExtractFilter(django_filters.FilterSet):
    class Meta:
        model = Extract
        fields = {
            "corpus_action": ["isnull"],
            "name": ["exact", "contains"],
            "created": ["lte", "gte"],
            "started": ["lte", "gte"],
            "finished": ["lte", "gte"],
            "corpus": ["exact"],
        }


class DatacellFilter(django_filters.FilterSet):

    in_corpus_with_id = filters.CharFilter(method="in_corpus")
    for_document_with_id = filters.CharFilter(method="for_document")

    def in_corpus(self, queryset: QuerySet, name: str, value: Any) -> QuerySet:
        return queryset.filter(corpus=from_global_id(value)[1]).distinct()

    def for_document(self, queryset: QuerySet, name: str, value: Any) -> QuerySet:
        return queryset.filter(documents_id=from_global_id(value)[1]).distinct()

    class Meta:
        model = Datacell
        fields = {
            "data_definition": ["exact"],
            "started": ["lte", "gte"],
            "completed": ["lte", "gte"],
            "failed": ["lte", "gte"],
        }


class DocumentRelationshipFilter(django_filters.FilterSet):
    """Filter set for DocumentRelationship model."""

    annotation_label_text = filters.CharFilter(
        field_name="annotation_label__text", lookup_expr="iexact"
    )

    class Meta:
        model = DocumentRelationship
        fields = [
            "relationship_type",
            "source_document",
            "target_document",
            "annotation_label",
            "creator",
            "is_public",
        ]


class ConversationFilter(django_filters.FilterSet):
    """Filter set for Conversation model."""

    document_id = filters.CharFilter(method="filter_by_document_id")
    corpus_id = filters.CharFilter(method="filter_by_corpus_id")
    has_corpus = filters.BooleanFilter(method="filter_has_corpus")
    has_document = filters.BooleanFilter(method="filter_has_document")
    # Case-insensitive title search. Declared explicitly instead of via the
    # Meta ``"title": ["contains"]`` shortcut so the lookup is ILIKE rather
    # than case-sensitive LIKE — a search-box query like "merger" must match
    # a Title-Cased "Merger ..." thread. Deliberately named ``title__contains``
    # so the generated GraphQL argument stays ``title_Contains`` and existing
    # clients (discover search, thread lists) need no change.
    title__contains = filters.CharFilter(field_name="title", lookup_expr="icontains")

    def filter_by_document_id(
        self, queryset: QuerySet, name: str, value: Any
    ) -> QuerySet:
        named = visible_rows(self, Document).filter(pk=from_global_id(value)[1])
        return queryset.filter(chat_with_document__in=named)

    def filter_by_corpus_id(
        self, queryset: QuerySet, name: str, value: Any
    ) -> QuerySet:
        named = visible_rows(self, Corpus).filter(pk=from_global_id(value)[1])
        return queryset.filter(chat_with_corpus__in=named)

    def filter_has_corpus(self, queryset: QuerySet, name: str, value: Any) -> QuerySet:
        """Whether they name a corpus, as far as the caller can tell."""
        named = Q(chat_with_corpus__in=visible_rows(self, Corpus))
        return queryset.filter(named if value else ~named)

    def filter_has_document(
        self, queryset: QuerySet, name: str, value: Any
    ) -> QuerySet:
        """Whether they name a document, as far as the caller can tell."""
        named = Q(chat_with_document__in=visible_rows(self, Document))
        return queryset.filter(named if value else ~named)

    class Meta:
        model = Conversation
        # ``title`` is intentionally absent here — its ``contains`` lookup is
        # provided by the declared ``title__contains`` filter above so the
        # match is case-insensitive.
        fields = {
            "created_at": ["gte", "lte"],
            "conversation_type": ["exact"],
        }


class ChatMessageFilter(django_filters.FilterSet):
    """Filter set for ChatMessage model."""

    class Meta:
        model = ChatMessage
        fields = {
            "msg_type": ["exact"],
            "conversation_id": ["exact"],
            "source_document_id": ["exact"],
            "created_at": ["gte", "lte"],
            "creator_id": ["exact"],
            "is_public": ["exact"],
        }


class BadgeFilter(django_filters.FilterSet):
    """Filter set for Badge model."""

    corpus_id = filters.CharFilter(method="filter_by_corpus_id")

    def filter_by_corpus_id(
        self, queryset: QuerySet, name: str, value: Any
    ) -> QuerySet:
        """Filter badges by corpus ID."""
        if value:
            django_pk = from_global_id(value)[1]
            return queryset.filter(corpus_id=django_pk)
        return queryset

    class Meta:
        model = Badge
        fields = {
            "badge_type": ["exact"],
            "is_auto_awarded": ["exact"],
            "name": ["contains", "exact"],
        }


class UserBadgeFilter(django_filters.FilterSet):
    """Filter set for UserBadge model."""

    user_id = filters.CharFilter(method="filter_by_user_id")
    badge_id = filters.CharFilter(method="filter_by_badge_id")
    corpus_id = filters.CharFilter(method="filter_by_corpus_id")

    def filter_by_user_id(self, queryset: QuerySet, name: str, value: Any) -> QuerySet:
        """Filter user badges by user ID."""
        if value:
            django_pk = from_global_id(value)[1]
            return queryset.filter(user_id=django_pk)
        return queryset

    def filter_by_badge_id(self, queryset: QuerySet, name: str, value: Any) -> QuerySet:
        """Filter user badges by badge ID."""
        if value:
            django_pk = from_global_id(value)[1]
            return queryset.filter(badge_id=django_pk)
        return queryset

    def filter_by_corpus_id(
        self, queryset: QuerySet, name: str, value: Any
    ) -> QuerySet:
        """Filter user badges by corpus ID."""
        if value:
            django_pk = from_global_id(value)[1]
            return queryset.filter(corpus_id=django_pk)
        return queryset

    class Meta:
        model = UserBadge
        fields = {
            "awarded_at": ["gte", "lte"],
        }


class AgentConfigurationFilter(django_filters.FilterSet):
    """Filter set for AgentConfiguration model."""

    corpus_id = filters.CharFilter(method="filter_by_corpus_id")

    def filter_by_corpus_id(
        self, queryset: QuerySet, name: str, value: Any
    ) -> QuerySet:
        """Filter agent configurations by corpus ID."""
        if value:
            django_pk = from_global_id(value)[1]
            return queryset.filter(corpus_id=django_pk)
        return queryset

    class Meta:
        from opencontractserver.agents.models import AgentConfiguration

        model = AgentConfiguration
        fields = {
            "scope": ["exact"],
            "is_active": ["exact"],
            "name": ["contains", "exact"],
        }


class ModerationActionFilter(django_filters.FilterSet):
    """Filter set for ModerationAction model."""

    class Meta:
        model = ModerationAction
        fields = {
            "action_type": ["exact", "in"],
            "created": ["gte", "lte"],
        }

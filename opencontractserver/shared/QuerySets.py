import hashlib
from collections.abc import Iterator
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Optional, TypeVar

from django.db import models
from django.db.models.sql import Query
from django.db.models.sql.where import WhereNode
from django.utils import timezone
from tree_queries.compiler import TreeColumn
from tree_queries.query import TreeQuerySet

from opencontractserver.constants.annotations import (
    ANNOTATION_COUNT_CACHE_PREFIX,
    ANNOTATION_COUNT_CACHE_TTL_SECONDS,
)
from opencontractserver.shared.mixins import VectorSearchViaEmbeddingMixin
from opencontractserver.shared.user_can_mixin import UserCanMixin

# At runtime this is a bare mixin (no QuerySet base) so it can be combined
# ahead of a concrete ``models.QuerySet`` subclass without MRO/metaclass
# clashes. For type-checking we declare ``models.QuerySet`` as the base so
# mypy resolves the inherited ``_result_cache``/``query`` attributes and the
# ``super().count()`` call against the real QuerySet API.
if TYPE_CHECKING:
    _CachedCountBase = models.QuerySet
else:
    _CachedCountBase = object


class CachedCountQuerySetMixin(_CachedCountBase):
    """Mixin that caches a queryset's ``COUNT(*)`` keyed by its compiled SQL.

    Motivation (issue #1908): graphene-django 3.2.3 calls ``.count()``
    *eagerly* inside ``DjangoConnectionField.resolve_connection`` — regardless
    of whether the client selected ``totalCount`` — and ``CountableConnection``
    then resolves ``total_count`` with a second ``.count()``. For the un-scoped
    annotation browse that COUNT runs over the full permission-filtered set, so
    it dominates page latency and fires again on every infinite-scroll page.

    Retained after issue #1906 (justified, not a leftover band-aid): Tier 3
    de-joined ``AnnotationQuerySet.visible_to_user`` (correlated ``EXISTS``
    instead of the ``structural_set__documents`` join) and dropped the trailing
    ``.distinct()``, so the COUNT no longer pays for a fan-out + dedup. But a
    ``COUNT(*)`` over the permission predicate is an OR across several
    dimensions (creator / public / structural / analysis / extract / doc /
    corpus); no single index satisfies that OR, so the count stays an O(n)
    scan that graphene re-fires on every page. Caching the exact value still
    earns its keep on hundreds of thousands of rows. Issue #1906's removal was
    explicitly conditioned on the count becoming "index-cheap"; it does not, so
    the cache stays.

    Casting a queryset to a subclass that mixes this in turns BOTH counts into
    a single cache lookup. The key is the compiled SQL string, which inlines
    the per-user visibility predicate and every active filter — so it is
    naturally user- and filter-scoped and two different users (or two
    different filter combinations) never share a cached value. The value is
    exact when fresh and stale by at most ``_count_cache_ttl`` after a
    create/delete, which is acceptable for a headline tile.

    Clone-safety: Django's ``_clone()``/``_chain()`` reconstruct via
    ``self.__class__(...)``, so the cached-count behaviour survives the
    pagination slicing graphene performs before it reads ``total_count``.

    Concrete subclasses set ``_count_cache_ttl`` and ``_count_cache_prefix``.
    """

    # Concrete subclasses MUST override ``_count_cache_ttl`` with a positive
    # number of seconds. The ``0`` sentinel means "not configured" and bypasses
    # the cache entirely (count runs live) — we deliberately avoid passing it to
    # ``cache.set``, whose meaning for ``0`` is backend-dependent: LocMemCache
    # treats it as "never expire", other backends as "expire immediately".
    _count_cache_ttl: int = 0
    _count_cache_prefix: str = "oc:qs_count"

    def count(self) -> int:
        # If the rows are already in memory (e.g. a parent resolver prefetched
        # this queryset), behave exactly like a plain QuerySet and avoid both
        # the SQL hash and the cache round-trip.
        if self._result_cache is not None:
            return len(self._result_cache)

        # Unconfigured TTL → behave like a plain QuerySet (no caching). Prevents
        # a subclass that forgets to set ``_count_cache_ttl`` from silently
        # caching forever under LocMemCache (see the attribute comment above).
        if self._count_cache_ttl <= 0:
            return super().count()

        from django.core.cache import cache

        sql = str(self.query)
        # ``str(self.query)`` compiles the full SQL (several OR'd visibility
        # subqueries + EXISTS clauses for the annotation browse). That cost is
        # intentionally inside the miss path — do NOT hoist it above the cache
        # lookup; the whole point is to pay it at most once per TTL per filter.
        #
        # Cache-key determinism assumption: the compiled SQL (with parameters
        # interpolated) must be stable for a given user+filter combination.
        # That holds today because the visibility predicate and any label/type
        # filters compile to fixed subqueries. A future filter that bakes a
        # volatile value into the SQL — ``now()``, an unordered ``IN`` list
        # built from a ``set``, or a locale-sensitive comparison — would make
        # the digest unstable and turn every call into a miss. Keep filters on
        # this path order-stable and value-free.
        digest = hashlib.sha256(sql.encode("utf-8")).hexdigest()
        cache_key = f"{self._count_cache_prefix}:{digest}"

        # Degrade gracefully on a cache-backend outage (e.g. a transient Redis
        # blip): the eager graphene-django count path means an unhandled cache
        # error would otherwise break the entire annotations browse page rather
        # than just losing the optimisation. Fall back to a live COUNT.
        try:
            cached = cache.get(cache_key)
            if cached is not None:
                return cached
            value = super().count()
            cache.set(cache_key, value, self._count_cache_ttl)
            return value
        except Exception:  # noqa: BLE001 — cache must never break the page
            return super().count()


# Compatibility for code calling the orphan filter directly.
_QS = TypeVar("_QS", bound=models.QuerySet)


def _exclude_soft_deleted_doc_orphans(qs: _QS) -> _QS:
    from opencontractserver.shared.services.authorization.corpuses import (
        without_deleted_documents,
    )

    return without_deleted_documents(qs)


def _parts(expression: Any) -> Iterator[Any]:
    """An expression and everything inside it, conditions of a CASE included."""
    if isinstance(expression, WhereNode):
        for child in expression.children:
            yield from _parts(child)
    elif hasattr(expression, "flatten"):  # ``none()`` leaves a bare node.
        for part in expression.flatten():
            if isinstance(part, WhereNode):
                yield from _parts(part)
            else:
                yield part


def _needs_tree_walk(query: Query) -> bool:
    """Whether the rows depend on the walk: its path, depth or order, or its filter."""
    ranked = getattr(query, "rank_table_query", None)  # Set by ``tree_filter()``.
    return bool(ranked is not None and ranked.query.where) or any(
        isinstance(part, TreeColumn)
        for expression in (query.where, *query.annotation_select.values())
        for part in _parts(expression)
    )


class PermissionedTreeQuerySet(UserCanMixin, TreeQuerySet):
    """Tree-aware queryset that exposes the standard ``user_can`` surface.

    ``user_can`` is inherited from ``UserCanMixin`` (delegates to
    ``can_access``). See ``BaseVisibilityManager.user_can`` for the
    contract — both surfaces converge on the same logic so that filter
    (``visible_to_user``) and check (``user_can``) decisions stay aligned.
    """

    def approved(self) -> "PermissionedTreeQuerySet":
        return self.filter(approved=True)

    def rejected(self) -> "PermissionedTreeQuerySet":
        return self.filter(rejected=True)

    def pending(self) -> "PermissionedTreeQuerySet":
        return self.filter(approved=False, rejected=False)

    def recent(self, days: int = 30) -> "PermissionedTreeQuerySet":
        recent_date = timezone.now() - timedelta(days=days)
        return self.filter(created__gte=recent_date)

    def with_comments(self) -> "PermissionedTreeQuerySet":
        return self.exclude(comment="")

    def by_creator(self, creator: Any) -> "PermissionedTreeQuerySet":
        return self.filter(creator=creator)

    def visible_to_user(self, user: Any) -> "PermissionedTreeQuerySet":
        """Apply ordinary READ before adding the tree traversal columns."""
        from opencontractserver.shared.services.authorization.standard import (
            readable_tree,
        )

        queryset = self.filter(readable_tree(self.model, user)).distinct()

        # Apply model-specific optimizations
        model_name = self.model._meta.model_name
        if model_name == "corpus":
            queryset = queryset.select_related(
                "creator",
                "label_set",
                "user_lock",
            )

        return queryset.with_tree_fields()

    def resolve_expression(self, *args: Any, **kwargs: Any) -> Any:
        """
        Leave the tree walk out when this queryset becomes a subquery.

        The walk is a recursive query over the whole table. ``corpus__in=<rows>``
        would pay for it on every permission check and use none of it. A slice
        depends on its order, ``descendants()`` on its paths and ``tree_filter()``
        on which rows were walked.
        """
        if self.query.is_sliced or _needs_tree_walk(self.query):
            return super().resolve_expression(*args, **kwargs)
        rows = self.all().without_tree_fields()  # It changes the queryset itself.
        return super(PermissionedTreeQuerySet, rows).resolve_expression(*args, **kwargs)

    def with_tree_fields(self, tree_fields: bool = True) -> "PermissionedTreeQuerySet":
        # Keep the parent's signature: ``without_tree_fields()`` calls this
        # with ``tree_fields=False`` and raised TypeError when it was dropped.
        return super().with_tree_fields(tree_fields)


class UserFeedbackQuerySet(models.QuerySet):
    def approved(self) -> "UserFeedbackQuerySet":
        return self.filter(approved=True)

    def rejected(self) -> "UserFeedbackQuerySet":
        return self.filter(rejected=True)

    def pending(self) -> "UserFeedbackQuerySet":
        return self.filter(approved=False, rejected=False)

    def recent(self, days: int = 30) -> "UserFeedbackQuerySet":
        recent_date = timezone.now() - timedelta(days=days)
        return self.filter(created__gte=recent_date)

    def with_comments(self) -> "UserFeedbackQuerySet":
        return self.exclude(comment="")

    def by_creator(self, creator: Any) -> "UserFeedbackQuerySet":
        return self.filter(creator=creator)

    def visible_to_user(self, user: Any) -> "UserFeedbackQuerySet":
        from opencontractserver.shared.services.authorization.annotations import (
            readable_feedback,
        )

        return self.filter(readable_feedback(self.model, user)).distinct()


class PermissionQuerySet(models.QuerySet):
    def visible_to_user(
        self, user: Any, perm: Optional[str] = None
    ) -> "PermissionQuerySet":
        from opencontractserver.shared.services.authorization.standard import readable

        return self.filter(readable(self.model, user)).distinct()


class DocumentQuerySet(PermissionQuerySet, VectorSearchViaEmbeddingMixin):
    """
    Custom QuerySet for Document that includes permission filtering
    with object-permission checks and vector-based search.
    """


class AnnotationQuerySet(PermissionQuerySet, VectorSearchViaEmbeddingMixin):
    """
    Custom QuerySet for Annotation model, combining:
      - PermissionQuerySet for permission-based filtering
      - VectorSearchViaEmbeddingMixin for vector-based search

    CTE support: django-cte 3.0+ provides the standalone with_cte() function
    that works on any queryset, so CTEQuerySet inheritance is no longer needed.
    """

    def visible_to_user(
        self, user: Any, perm: Optional[str] = None
    ) -> "AnnotationQuerySet":
        from opencontractserver.shared.services.authorization.annotations import (
            browse_annotations,
        )

        return browse_annotations(self, user)

    def with_cached_count(self) -> "CachedCountAnnotationQuerySet":
        """Return a clone whose ``.count()`` is cached (issue #1908).

        Used only by the un-scoped annotations browse, where the exact
        ``totalCount`` over the full permission-filtered set is the dominant
        cost. Document- and corpus-scoped annotation queries deliberately do
        NOT call this — their counts are bounded and must stay live so a count
        badge updates immediately after an edit.

        The returned clone is an instance of ``CachedCountAnnotationQuerySet``;
        because ``_clone()`` preserves ``self.__class__``, any further
        ``.select_related()`` / ``.filter()`` / pagination slicing keeps the
        cached-count behaviour. See ``CachedCountQuerySetMixin``.
        """
        # Reassigning ``__class__`` on a fresh ``_chain()`` clone is an
        # intentional, well-established Django-internal technique for swapping a
        # queryset to a subclass without re-running the query construction. It
        # is safe here because ``CachedCountAnnotationQuerySet`` only ADDS the
        # cached ``.count()`` and shares ``AnnotationQuerySet``'s state layout.
        clone = self._chain()  # type: ignore[attr-defined]
        clone.__class__ = CachedCountAnnotationQuerySet
        return clone


class CachedCountAnnotationQuerySet(CachedCountQuerySetMixin, AnnotationQuerySet):
    """``AnnotationQuerySet`` whose ``COUNT(*)`` is cached.

    Reached via ``AnnotationQuerySet.with_cached_count()`` rather than
    instantiated directly. The cache TTL/namespace come from
    ``opencontractserver.constants.annotations`` so the value and the
    documentation of the freshness window live in one place.
    """

    _count_cache_ttl = ANNOTATION_COUNT_CACHE_TTL_SECONDS
    _count_cache_prefix = ANNOTATION_COUNT_CACHE_PREFIX


class NoteQuerySet(PermissionQuerySet, VectorSearchViaEmbeddingMixin):
    """Notes inherit parent access with an independent author exception."""

    def visible_to_user(self, user: Any, perm: Optional[str] = None) -> "NoteQuerySet":
        from opencontractserver.shared.services.authorization.annotations import (
            readable_notes,
        )

        return self.filter(readable_notes(user)).distinct()

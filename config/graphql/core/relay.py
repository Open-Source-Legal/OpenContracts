"""Relay machinery reproducing graphene / graphene-django wire semantics.

Provides:

* ``Node`` — the relay interface with graphene-format global IDs
  (``base64("TypeName:pk")``).
* a **type registry** mapping GraphQL type names to their Django model and
  per-type hooks (``get_queryset`` / ``get_node``), mirroring
  ``DjangoObjectType`` Meta behaviour.
* ``PageInfo`` / connection factories producing ``XTypeConnection`` /
  ``XTypeEdge`` types byte-compatible with graphene's SDL output
  (including ``CountableConnection.totalCount`` and
  ``PdfPageAwareConnection.currentPage`` / ``pageCount``).
* ``resolve_django_connection`` — a faithful port of
  ``graphene_django.fields.DjangoConnectionField.connection_resolver`` +
  ``DjangoFilterConnectionField`` filterset application, including the
  1-based ``offset``→``after`` conversion, ``RELAY_CONNECTION_MAX_LIMIT``
  enforcement and ``arrayconnection`` cursors.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Optional

import django.db.models
import strawberry
from django.core.exceptions import ValidationError
from django.db.models import BigIntegerField, Count, Manager, QuerySet

from config.graphql.core.pages import answer_for_page, as_page, is_listed
from opencontractserver.shared.QuerySets import CachedCountQuerySetMixin
from opencontractserver.shared.request_memo import request_memo
from opencontractserver.shared.services.authorization import not_found as note_not_found
from opencontractserver.shared.services.authorization import opened
from opencontractserver.utils.ids import (
    cursor_to_offset,
    from_global_id,
    get_offset_with_default,
    offset_to_cursor,
    to_global_id,
)

logger = logging.getLogger(__name__)

# graphene's GRAPHENE["RELAY_CONNECTION_MAX_LIMIT"] equivalent.
RELAY_CONNECTION_MAX_LIMIT = 100


# --------------------------------------------------------------------------- #
# Type registry                                                               #
# --------------------------------------------------------------------------- #


class TypeRegistryEntry:
    __slots__ = (
        "type_name",
        "strawberry_type",
        "model",
        "get_queryset",
        "get_node",
        "batch_fk",
        "cache_fk",
    )

    def __init__(
        self,
        type_name: str,
        strawberry_type: type,
        model: type[django.db.models.Model] | None,
        get_queryset: Callable[[QuerySet, Any], QuerySet] | None = None,
        get_node: Callable[[Any, str], Any] | None = None,
        batch_fk: bool = False,
        cache_fk: bool = False,
    ) -> None:
        self.type_name = type_name
        self.strawberry_type = strawberry_type
        self.model = model
        self.get_queryset = get_queryset
        self.get_node = get_node
        self.batch_fk = get_queryset is not None and (batch_fk or get_node is None)
        self.cache_fk = cache_fk


_TYPE_REGISTRY: dict[str, TypeRegistryEntry] = {}
_MODEL_PRIMARY_TYPE: dict[type, str] = {}


def register_type(
    type_name: str,
    strawberry_type: type,
    model: type[django.db.models.Model] | None = None,
    *,
    get_queryset: Callable[[QuerySet, Any], QuerySet] | None = None,
    get_node: Callable[[Any, str], Any] | None = None,
    batch_fk: bool = False,
    cache_fk: bool = False,
    primary: bool = True,
) -> None:
    """Register a strawberry type so relay helpers can find its model/hooks.

    ``primary=False`` keeps a secondary type (e.g. a ``_WRITE`` variant of a
    model that already has a canonical read type) out of the model→type map
    used for interface type resolution.

    ``get_node`` backs the singular ``xxx(id:)`` / relay ``node(id:)`` lookup.

    The other two options are for foreign keys (``resolve_visible_fk``):

    - ``batch_fk=True`` declares that ``get_node`` finds exactly the rows that
      ``get_queryset`` keeps, so the targets of a whole page may be looked up
      through ``get_queryset``. A type without a ``get_node`` has no other rule
      and is always looked up that way.
    - ``cache_fk=True`` keeps the targets until the request ends or changes rights, for
      a type that rows of many separate pages point to. ``get_node`` lookups
      never read this cache: a permission may change between two of them.
    """
    _TYPE_REGISTRY[type_name] = TypeRegistryEntry(
        type_name,
        strawberry_type,
        model,
        get_queryset,
        get_node,
        batch_fk,
        cache_fk,
    )
    if model is not None and primary and model not in _MODEL_PRIMARY_TYPE:
        _MODEL_PRIMARY_TYPE[model] = type_name

    # Port of ``DjangoObjectType.is_type_of`` (graphene-django): resolvers
    # return Django MODEL INSTANCES for model-backed types, but strawberry
    # auto-generates an ``isinstance``-against-the-strawberry-class
    # ``is_type_of`` for every type that implements an interface (``Node``),
    # which rejects ORM objects with "Expected value of type 'XType' but
    # got: <X instance>". Install the graphene-django semantics instead:
    # a model instance (or an actual strawberry-type instance) satisfies
    # the type. Only set when strawberry hasn't been given an explicit
    # hook already.
    if model is not None:
        definition = getattr(strawberry_type, "__strawberry_definition__", None)
        if definition is not None and definition.is_type_of is None:

            def _is_type_of(
                obj: Any, _info: Any, _types: tuple = (strawberry_type, model)
            ) -> bool:
                return isinstance(obj, _types)

            definition.is_type_of = _is_type_of


def get_registry_entry(type_name: str) -> TypeRegistryEntry | None:
    return _TYPE_REGISTRY.get(type_name)


def type_name_for_instance(instance: Any) -> str | None:
    """Best-effort GraphQL type name for a Django model instance."""
    for klass in type(instance).__mro__:
        name = _MODEL_PRIMARY_TYPE.get(klass)
        if name is not None:
            return name
    return None


def visible_model_queryset(queryset: QuerySet, info: Any) -> QuerySet:
    """The rows of a connection that the model's policy shows to the viewer."""
    from opencontractserver.shared.services.authorization.policies import visible

    return visible(queryset, info.context.user)


def apply_type_get_queryset(type_name: str, queryset: Any, info: Any) -> Any:
    """Every model connection must explicitly declare how its rows are authorized."""
    entry = _TYPE_REGISTRY.get(type_name)
    if entry is None or entry.get_queryset is None or entry.model is not queryset.model:
        logger.error("Missing or mismatched queryset policy for %s", type_name)
        return queryset.none()
    return entry.get_queryset(queryset, info)


# --------------------------------------------------------------------------- #
# Node interface + global-id resolution                                        #
# --------------------------------------------------------------------------- #


def _resolve_node_id(root: Any, info: Any) -> str:
    """Global-ID resolver — graphene format ``base64("TypeName:pk")``.

    The concrete runtime parent type name is used, matching graphene's
    behaviour for types that implement the ``Node`` interface.
    """
    type_name = info._raw_info.parent_type.name
    return to_global_id(type_name, root.pk)


@strawberry.interface(name="Node", description="An object with an ID")
class Node:
    @strawberry.field(name="id", description="The ID of the object")
    def id(self, info: strawberry.Info) -> strawberry.ID:
        return strawberry.ID(_resolve_node_id(self, info))


def get_node_from_global_id(
    info: Any, global_id: str, only_type_name: str | None = None
) -> Any:
    """Relay node fetch matching graphene-django's ``relay.Node.Field``.

    A custom node policy takes precedence. Otherwise use exactly the same
    visibility scope as connections. Missing policies deny access.

    Returns the instance, or raises the model's ``DoesNotExist`` with a
    unified (IDOR-safe) message. Malformed pks (a global id passed where a
    raw pk is expected, or an out-of-range value) also raise ``DoesNotExist``
    rather than a 500.
    """
    _type, _pk = from_global_id(global_id)
    entry = _TYPE_REGISTRY.get(_type)
    if entry is None or entry.model is None:
        raise Exception(f'Relay Node "{_type}" not found in schema')

    if only_type_name is not None and _type != only_type_name:
        raise AssertionError(f"Must receive a {only_type_name} id.")

    # Stash the type name announced by the global id so interface
    # type resolution can honour it (e.g. ``node(id:)`` fields).
    try:
        info.context._node_type_hint = _type
    except AttributeError:
        # Frozen/immutable context — hint is best-effort only.
        pass

    not_found = entry.model.DoesNotExist(  # type: ignore[attr-defined]
        f"{entry.model.__name__} matching query does not exist."
    )

    if entry.get_node is not None:
        try:
            node = entry.get_node(info, _pk)
        except (ValueError, TypeError, OverflowError):
            # Malformed / out-of-range pk from untrusted input reaching a
            # ``get_node`` hook that casts it (e.g. ``int(pk)``) — treat as
            # not-found, the same IDOR-safe branch the default path takes
            # below, rather than surfacing a raw ``ValueError``.
            raise not_found
        if node is None:
            note_not_found(info.context.user, entry.model, _pk)
            raise not_found
        opened(info.context.user, entry.model, node.pk)
        return node

    queryset = apply_type_get_queryset(
        _type, entry.model._default_manager.get_queryset(), info
    )
    try:
        row = queryset.get(pk=_pk)
    except entry.model.DoesNotExist:  # type: ignore[attr-defined]
        note_not_found(info.context.user, entry.model, _pk)
        raise not_found
    except (ValueError, TypeError, OverflowError):
        # Malformed / out-of-range pk from untrusted input — treat as
        # not-found (graphene-django never surfaced a 500 here).
        raise not_found
    opened(info.context.user, entry.model, row.pk)
    return row


# --------------------------------------------------------------------------- #
# PageInfo + connection value objects                                          #
# --------------------------------------------------------------------------- #


@strawberry.type(
    name="PageInfo",
    description=(
        "The Relay compliant `PageInfo` type, containing data necessary to"
        " paginate this connection."
    ),
)
class PageInfo:
    has_next_page: bool = strawberry.field(
        description="When paginating forwards, are there more items?"
    )
    has_previous_page: bool = strawberry.field(
        description="When paginating backwards, are there more items?"
    )
    start_cursor: str | None = strawberry.field(
        description="When paginating backwards, the cursor to continue."
    )
    end_cursor: str | None = strawberry.field(
        description="When paginating forwards, the cursor to continue."
    )


def _count(iterable: Any) -> int:
    if isinstance(iterable, QuerySet):
        return iterable.count()
    return len(iterable) if iterable is not None else 0


class ConnectionValue:
    """Runtime value returned by connection resolvers.

    Plain attribute container — the strawberry connection types generated by
    ``make_connection_types`` read ``edges`` / ``page_info`` off it via
    default (getattr) resolution, and the ``totalCount`` / page-aware
    resolvers read ``iterable`` / ``length``.

    Edges and page info may be a zero-argument callable, which runs on first read,
    and so does the count if no length is given. A query that selects only
    ``totalCount`` then never loads the rows, and one that does not select it never
    counts them.
    """

    __slots__ = ("_edges", "_page_info", "iterable", "_length")

    def __init__(
        self,
        edges: list[EdgeValue] | Callable[[], list[EdgeValue]],
        page_info: PageInfo | Callable[[], PageInfo],
        length: int | None = None,
        iterable: Any = None,
    ) -> None:
        self._edges = edges
        self._page_info = page_info
        self._length = length
        self.iterable = iterable

    @property
    def edges(self) -> list[EdgeValue]:
        if callable(self._edges):
            self._edges = self._edges()
        return self._edges

    @property
    def page_info(self) -> PageInfo:
        if callable(self._page_info):
            self._page_info = self._page_info()
        return self._page_info

    @property
    def length(self) -> int:
        """How many rows there are on all pages together. Counts them on first read."""
        if self._length is None:
            self._length = _count(self.iterable)
        return self._length

    @property
    def is_counted(self) -> bool:
        return self._length is not None

    def set_length(self, length: int) -> None:
        self._length = length


class EdgeValue:
    __slots__ = ("node", "cursor")

    def __init__(self, node: Any, cursor: str) -> None:
        self.node = node
        self.cursor = cursor


def _resolve_total_count(root: ConnectionValue, info: strawberry.Info) -> int:
    """Port of ``config.graphql.base.CountableConnection.resolve_total_count``."""
    return root.length


def _resolve_current_page(root: ConnectionValue, info: strawberry.Info) -> int:
    """Port of ``PdfPageAwareConnection.resolve_current_page``."""
    return 1


def _resolve_page_count(root: ConnectionValue, info: strawberry.Info) -> int:
    """Port of ``PdfPageAwareConnection.resolve_page_count``."""
    return max(list(root.iterable.values_list("page", flat=True).distinct()))


def make_connection_types(
    node_type: type,
    *,
    type_name: str,
    countable: bool = True,
    pdf_page_aware: bool = False,
) -> type:
    """Create ``{X}Connection`` + ``{X}Edge`` strawberry types.

    Field names, nullability, and descriptions match graphene's relay
    connection output exactly (see the golden SDL). Returns the connection
    class; the edge class is attached as ``.Edge``.
    """
    connection_name = type_name
    assert connection_name.endswith("Connection"), connection_name
    edge_name = connection_name[: -len("Connection")] + "Edge"

    edge_cls = type(
        edge_name,
        (),
        {
            "__annotations__": {
                "node": Optional[node_type],
                "cursor": str,
            },
            "node": strawberry.field(description="The item at the end of the edge"),
            "cursor": strawberry.field(description="A cursor for use in pagination"),
        },
    )
    edge_cls = strawberry.type(
        edge_cls,
        name=edge_name,
        description=(
            f"A Relay edge containing a `{connection_name[: -len('Connection')]}`"
            " and its cursor."
        ),
    )

    namespace: dict[str, Any] = {
        "__annotations__": {
            "page_info": PageInfo,
            "edges": list[Optional[edge_cls]],  # type: ignore[valid-type]
        },
        "page_info": strawberry.field(
            description="Pagination data for this connection."
        ),
        "edges": strawberry.field(description="Contains the nodes in this connection."),
    }
    if countable:
        namespace["total_count"] = strawberry.field(
            resolver=_resolve_total_count, graphql_type=Optional[int]
        )
    if pdf_page_aware:
        namespace["current_page"] = strawberry.field(
            resolver=_resolve_current_page, graphql_type=Optional[int]
        )
        namespace["page_count"] = strawberry.field(
            resolver=_resolve_page_count, graphql_type=Optional[int]
        )

    connection_cls = type(connection_name, (), namespace)
    connection_cls = strawberry.type(connection_cls, name=connection_name)
    connection_cls.Edge = edge_cls  # type: ignore[attr-defined]
    return connection_cls


# --------------------------------------------------------------------------- #
# Connection resolution (graphene-django port)                                 #
# --------------------------------------------------------------------------- #


def maybe_queryset(value: Any) -> Any:
    if isinstance(value, Manager):
        return value.get_queryset()
    return value


def is_loaded(queryset: QuerySet) -> bool:
    """Whether ``queryset`` holds its rows, as a prefetched relation does.

    Any further filter or join on it would query them again.
    """
    return queryset._result_cache is not None


def _in_fixed_order(rows: QuerySet) -> QuerySet:
    """``rows`` with the key of the row as the last thing they are sorted by.

    The database returns rows with equal sort keys in any order, and in another one for
    the next page. Pages would repeat some of them and skip others.
    """
    query = rows.query
    if is_loaded(rows) or query.is_sliced:
        return rows
    if not rows.ordered:
        return rows.order_by("pk")
    if query.combinator or query.extra_order_by:
        return rows
    options = query.get_meta()
    keys = tuple(query.order_by or options.ordering or ())
    unique = {"pk", "-pk", options.pk.name, f"-{options.pk.name}"}
    return rows if unique.intersection(map(str, keys)) else rows.order_by(*keys, "pk")


def _page_from_the_front(rows: QuerySet, start: int, size: int) -> ConnectionValue:
    """``size`` rows from ``start`` on, without counting all of them.

    The query asks for one row more, which tells whether another page follows. If none
    does, this is the end of the list, and its length needs no query either.
    """
    if start < 0:
        raise ValueError("Negative indexing is not supported.")
    follows = False

    def load_edges() -> list[EdgeValue]:
        nonlocal follows
        # A cursor can name any number, also one that is too large for the database.
        if start + size + 1 > BigIntegerField.MAX_BIGINT:
            return []
        counted = connection.is_counted and not isinstance(
            rows, CachedCountQuerySetMixin
        )
        if counted and connection.length <= start:
            return []
        found = list(rows[start : start + size + 1])
        follows = len(found) > size
        if not follows and not connection.is_counted and (found or start == 0):
            connection.set_length(start + len(found))
        return [
            EdgeValue(node=value, cursor=offset_to_cursor(start + index))
            for index, value in enumerate(as_page(found[:size], rows))
        ]

    def build_page_info() -> PageInfo:
        edges = connection.edges
        return PageInfo(
            start_cursor=edges[0].cursor if edges else None,
            end_cursor=edges[-1].cursor if edges else None,
            has_previous_page=False,
            has_next_page=follows,
        )

    connection = ConnectionValue(load_edges, build_page_info, iterable=rows)
    return connection


def resolve_connection_from_iterable(
    iterable: Any,
    args: dict[str, Any],
    max_limit: int | None = RELAY_CONNECTION_MAX_LIMIT,
    count: Callable[[], int] | None = None,
) -> ConnectionValue:
    """Port of ``DjangoConnectionField.resolve_connection``.

    ``count`` replaces the count query when the caller knows the length. Otherwise only
    ``totalCount`` and the arguments ``last`` and ``before`` count the rows of a query. A
    page from the front does without.
    """
    args = dict(args)

    # Remove the offset parameter and convert it to an after cursor
    # (1-based offset, exactly like graphene-django).
    offset = args.pop("offset", None)
    after = args.get("after")
    if offset:
        if after:
            offset += cursor_to_offset(after) + 1  # type: ignore[operator]
        args["after"] = offset_to_cursor(offset - 1)

    iterable = maybe_queryset(iterable)

    if (
        max_limit is not None
        and args.get("first", None) is None
        and args.get("last", None) is None
    ):
        args["first"] = max_limit
    first, last = args.get("first"), args.get("last")
    if isinstance(first, int) and first < 0:
        raise ValueError("Argument 'first' must be a non-negative integer.")
    if isinstance(last, int) and last < 0:
        raise ValueError("Argument 'last' must be a non-negative integer.")

    if isinstance(iterable, QuerySet):
        iterable = _in_fixed_order(iterable)

    if (
        isinstance(iterable, QuerySet)
        and not is_loaded(iterable)
        and count is None
        and isinstance(first, int)
        and last is None
        and not args.get("before")
    ):
        start = get_offset_with_default(args.get("after"), -1) + 1
        return _page_from_the_front(iterable, start, first)

    array_length = _count(iterable) if count is None else count()
    slice_start = min(
        get_offset_with_default(args.get("after"), -1) + 1,
        array_length,
    )

    # Compute the requested window before evaluating a queryset. Preserve
    # cursor bounds and directional page flags from the existing API.
    start_offset = max(slice_start, 0)
    end_offset = array_length
    after = args.get("after")
    before = args.get("before")
    after_offset = get_offset_with_default(after, -1)
    before_offset = get_offset_with_default(before, end_offset)
    if 0 <= after_offset < array_length:
        start_offset = max(start_offset, after_offset + 1)
    if 0 <= before_offset < array_length:
        end_offset = min(end_offset, before_offset)

    if isinstance(first, int):
        end_offset = min(end_offset, start_offset + first)
    if isinstance(last, int):
        start_offset = max(start_offset, end_offset - last)
    # Nothing lies between a cursor and one ahead of it.
    end_offset = max(end_offset, start_offset)

    window = iterable[slice_start:][
        start_offset - slice_start : end_offset - slice_start
    ]

    def load_edges() -> list[EdgeValue]:
        return [
            EdgeValue(node=value, cursor=offset_to_cursor(start_offset + index))
            for index, value in enumerate(as_page(window, iterable))
        ]

    def build_page_info() -> PageInfo:
        edges = connection.edges
        return PageInfo(
            start_cursor=edges[0].cursor if edges else None,
            end_cursor=edges[-1].cursor if edges else None,
            has_previous_page=isinstance(last, int)
            and start_offset > (after_offset + 1 if after else 0),
            has_next_page=isinstance(first, int)
            and end_offset < (before_offset if before else array_length),
        )

    connection = ConnectionValue(load_edges, build_page_info, array_length, iterable)
    return connection


def resolve_django_connection(
    *,
    resolved: Any,
    info: Any,
    args: dict[str, Any],
    node_type_name: str,
    default_manager: Manager | None = None,
    filterset_class: type | None = None,
    filter_args: dict[str, str] | None = None,
    max_limit: int | None = RELAY_CONNECTION_MAX_LIMIT,
    document_corpus_id: int | str | None = None,
    count: Callable[[], int] | None = None,
) -> ConnectionValue:
    """Port of ``DjangoConnectionField.connection_resolver`` +
    ``DjangoFilterConnectionField.resolve_queryset``.

    ``args`` maps **filter/relay argument names** (django-filter filter names
    for filterset args, i.e. snake/dunder case) to provided values; absent
    arguments must be omitted by the caller (strawberry ``UNSET`` stripped).
    ``filter_args`` maps filter names to themselves for filterset-backed
    fields (which subset of ``args`` belongs to the filterset). ``count`` is
    for connections without filters (see ``related_count_for_page``).
    """
    first = args.get("first")
    last = args.get("last")
    offset = args.get("offset")
    before = args.get("before")

    if max_limit:
        if first:
            assert first <= max_limit, (
                "Requesting {} records on the `{}` connection exceeds the "
                "`first` limit of {} records."
            ).format(first, info.field_name, max_limit)
            args["first"] = min(first, max_limit)

        if last:
            assert last <= max_limit, (
                "Requesting {} records on the `{}` connection exceeds the "
                "`last` limit of {} records."
            ).format(last, info.field_name, max_limit)
            args["last"] = min(last, max_limit)

    if offset is not None:
        assert before is None, (
            "You can't provide a `before` value at the same time as an "
            "`offset` value to properly paginate the `{}` connection."
        ).format(info.field_name)

    iterable = resolved
    if iterable is None:
        if default_manager is None:
            iterable = []
        else:
            iterable = default_manager
    iterable = maybe_queryset(iterable)

    if (
        node_type_name == "DocumentType"
        and document_corpus_id is not None
        and isinstance(iterable, QuerySet)
    ):
        # Relay must repeat the correct scope even for custom resolvers. A
        # corpus ID alone confers no access to the corpus or its documents.
        from opencontractserver.shared.services.authorization.corpuses import (
            documents_in_corpus,
        )

        iterable = documents_in_corpus(iterable, info.context.user, document_corpus_id)
    elif isinstance(iterable, QuerySet):
        iterable = maybe_queryset(
            apply_type_get_queryset(node_type_name, iterable, info)
        )

    if filterset_class is not None and isinstance(iterable, QuerySet):
        filter_kwargs = {
            name: value
            for name, value in args.items()
            if filter_args is not None and name in filter_args
        }
        is_filtered = any(value is not None for value in filter_kwargs.values())
        if is_filtered or not is_loaded(iterable):
            filterset = filterset_class(
                data=filter_kwargs, queryset=iterable, request=info.context
            )
            if filterset.is_valid():
                iterable = filterset.qs
            else:
                raise ValidationError(filterset.form.errors.as_json())

    if node_type_name == "DocumentType" and isinstance(iterable, QuerySet):
        from config.graphql.custom_resolvers import project_document_capabilities

        iterable = project_document_capabilities(iterable, info)

    relay_args = {
        key: value
        for key, value in args.items()
        if key in ("first", "last", "before", "after", "offset")
    }
    return resolve_connection_from_iterable(
        iterable, relay_args, max_limit=max_limit, count=count
    )


def related_count_for_page(
    root: Any, info: Any, relation_name: str, node_type_name: str
) -> int:
    """Count ``root``'s visible related rows, along with those of its page.

    ``relation_name`` is a reverse foreign key. The count applies the node
    type's ``get_queryset`` hook, as the connection over the same rows does.
    """
    foreign_key = root._meta.get_field(relation_name).field

    def load(rows: list[Any]) -> dict[Any, Any]:
        related = apply_type_get_queryset(
            node_type_name,
            foreign_key.model._default_manager.filter(
                **{f"{foreign_key.name}__in": rows}
            ),
            info,
        )
        return dict(
            related.order_by().values_list(foreign_key.attname).annotate(Count("pk"))
        )

    return answer_for_page(root, info, (relation_name, "count"), load) or 0


def resolve_django_list(root: Any, info: Any, value: Any, node_type_name: str) -> Any:
    """Port of ``DjangoListField.list_resolver`` — applies the node type's
    ``get_queryset`` hook to manager/queryset results."""
    queryset = maybe_queryset(value)
    if isinstance(queryset, QuerySet):
        queryset = maybe_queryset(
            apply_type_get_queryset(node_type_name, queryset, info)
        )
    return queryset


def _visible_fk_targets(entry: TypeRegistryEntry, info: Any, pks: set) -> dict:
    """Map ``pks`` to the visible rows of the type, and to None for the others."""
    assert entry.model is not None
    known: dict[Any, Any] = {}
    if entry.cache_fk:
        cache = request_memo("visible targets by type")
        viewer = getattr(info.context.user, "pk", None)
        known = cache.setdefault((entry.type_name, viewer), known)
    missing = pks - known.keys()
    if missing:
        queryset = apply_type_get_queryset(
            entry.type_name, entry.model._default_manager.filter(pk__in=missing), info
        )
        visible = {target.pk: target for target in as_page(queryset)}
        known.update({pk: visible.get(pk) for pk in missing})
    return known


def resolve_visible_fk(
    root: Any, info: Any, fk_id_attr: str, node_type_name: str
) -> Any:
    """Resolve a to-one FK field through the target type's visibility hook.

    Ports graphene-django's ``convert_field_to_djangomodel`` behaviour: an
    auto-generated FK / 1:1 field whose target ``DjangoObjectType`` overrode
    ``get_queryset`` was resolved via ``target.get_node(info, fk_pk)`` →
    ``get_queryset(...).get(pk)``, i.e. **permission-filtered per row**,
    resolving to ``None`` when the FK target was not visible to the caller.

    Strawberry's stock getattr resolver skips that filter — the connection /
    list / relay-node paths funnel through ``apply_type_get_queryset`` but a
    plain ``foo: T = strawberry.field(...)`` singular FK field does not — so
    such a field would leak the target row's fields across a permission
    boundary (e.g. an ``AnnotationType.corpus`` pointing at a private corpus,
    or a ``CorpusReferenceType.targetDocument`` in another corpus). This helper
    reinstates the target type's visibility filter.

    ``fk_id_attr`` is the raw id column (e.g. ``"corpus_id"``) so the pk is
    read off the already-loaded row without a DB hit. Returns ``None`` for a
    missing/invisible target — only valid on a **nullable** FK field — or a
    malformed stored id.

    The targets of all rows listed with ``root`` are looked up at once, unless
    the type has a ``get_node`` with a rule of its own (see ``register_type``).
    """
    fk_pk = getattr(root, fk_id_attr, None)
    if fk_pk is None:
        return None
    entry = _TYPE_REGISTRY.get(node_type_name)
    if entry is None or entry.model is None:
        return None
    # An id that was assigned rather than loaded may still be a string.
    to_key = entry.model._meta.pk.to_python
    try:
        if entry.batch_fk:
            if not is_listed(root):
                fk_pk = to_key(fk_pk)
                return _visible_fk_targets(entry, info, {fk_pk})[fk_pk]

            def load(rows: list[Any]) -> dict[Any, Any]:
                wanted = {
                    row.pk: to_key(getattr(row, fk_id_attr, None)) for row in rows
                }
                targets = _visible_fk_targets(entry, info, {*wanted.values()} - {None})
                return {pk: targets.get(fk_pk) for pk, fk_pk in wanted.items()}

            return answer_for_page(root, info, (fk_id_attr, node_type_name), load)
        if entry.get_node is not None:
            # Permission-aware hook (e.g. ``BaseService.get_or_none``).
            return entry.get_node(info, fk_pk)
        return None
    except (ValidationError, ValueError, TypeError, OverflowError):
        return None

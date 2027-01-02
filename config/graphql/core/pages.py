"""Answer a per-row field once for all the rows that were listed together.

A resolver runs once per row, so a field that queries the database turns a list
of twenty rows into twenty queries. Rows passed through ``as_page`` remember
each other, and the first row asked loads the answer for all of them. A field
that nobody selected still costs nothing.

Connections pass their rows through it (``relay.py``), and the schema does so for
every field that returns a plain list (``list_as_pages``).
"""

from __future__ import annotations

import functools
import weakref
from collections.abc import Callable, Iterable
from typing import Any

from django.db.models import Model, QuerySet
from graphql import (
    GraphQLObjectType,
    GraphQLSchema,
    get_named_type,
    get_nullable_type,
    is_list_type,
    is_object_type,
)

from opencontractserver.shared.services.base import BaseService

_PAGE_ATTR = "_oc_listed_page"


class _Page:
    __slots__ = ("_rows", "answers", "readable_by")

    def __init__(self, rows: list[Any], readable_by: Any) -> None:
        # Each row holds its page. Strong references back would form a cycle
        # that keeps every listed row in memory until a full collection.
        self._rows = [weakref.ref(row) for row in rows]
        self.answers: dict[tuple, dict[Any, Any]] = {}
        # Who is known to hold READ on all of them (``checked.py``).
        self.readable_by = readable_by

    def rows(self) -> list[Any]:
        return [row for ref in self._rows if (row := ref()) is not None]

    def __reduce__(self) -> tuple:
        # Pickled as None: a copy of a row is no longer listed with the others.
        return type(None), ()


def as_page(rows: Iterable[Any], query: Any = None) -> list[Any]:
    """Load ``rows`` and let them share the answers to per-row fields.

    ``query`` is the queryset that they were a part of, if they are loaded already.
    """
    listed = list(rows)
    # Primary keys tell rows apart only within one model.
    by_model: dict[type[Model], list[Model]] = {}
    for row in listed:
        if isinstance(row, Model):
            by_model.setdefault(type(row), []).append(row)
    for instances in by_model.values():
        page = _Page(
            instances, BaseService.readable_by(rows if query is None else query)
        )
        for row in instances:
            setattr(row, _PAGE_ATTR, page)
    return listed


def is_listed(row: Any) -> bool:
    return getattr(row, _PAGE_ATTR, None) is not None


def list_as_pages(schema: GraphQLSchema) -> None:
    """Pass what every field with a list of objects returns through ``as_page``."""
    for kind in schema.type_map.values():
        if not isinstance(kind, GraphQLObjectType) or kind.name.startswith("__"):
            continue
        for field in kind.fields.values():
            listed = is_list_type(get_nullable_type(field.type))
            if listed and is_object_type(get_named_type(field.type)):
                if field.resolve is not None:
                    field.resolve = _listing(field.resolve)


def _listing(resolve: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(resolve)
    def resolve_as_page(*args: Any, **kwargs: Any) -> Any:
        found = resolve(*args, **kwargs)
        if not isinstance(found, (QuerySet, list, tuple)):
            return found  # Nothing, or objects that are not rows.
        rows = list(found)
        # A part of a page that was loaded earlier stays in it.
        return rows if rows and is_listed(rows[0]) else as_page(rows, found)

    return resolve_as_page


def is_listed_as_readable(row: Any, user: Any) -> bool:
    """Whether a service listed ``row`` as one on which ``user`` holds READ."""
    page = getattr(row, _PAGE_ATTR, None)
    reader = page.readable_by if page is not None else None
    return reader is not None and reader.is_(user)


def listed_with(row: Any) -> list[Any]:
    """``row`` and the rows it was listed with."""
    page = getattr(row, _PAGE_ATTR, None)
    return [row] if page is None else page.rows()


def answer_for_page(
    row: Any, info: Any, field: Any, load: Callable[[list[Any]], dict[Any, Any]]
) -> Any:
    """``row``'s entry in ``load(rows)``, which runs once per page and viewer.

    ``load`` maps primary keys to answers and may leave out rows without one.
    """
    page = getattr(row, _PAGE_ATTR, None)
    answers = {} if page is None else page.answers
    key = (field, getattr(info.context.user, "pk", None))
    if key not in answers:
        answers[key] = load(listed_with(row))
    return answers[key].get(row.pk)

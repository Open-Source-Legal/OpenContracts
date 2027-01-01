"""What a loaded row belongs to, for one row or for a page of them.

Either of these finds it:

* ``ON_ROW`` takes what the row carries.
* ``BY_ID`` looks each parent up once for a request. Annotations come by the page and have
  few documents between them. What the row carries does not count: it may have been loaded
  before the last change.
"""

from typing import Any

from django.db.models import Prefetch, prefetch_related_objects

from opencontractserver.documents.models import Document
from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.shared.request_memo import request_memo


def _stored(model):
    if model is Document:
        return Document.objects.select_related("structural_annotation_set")
    return without_tree_walk(model._base_manager.all())


def _known(model):
    return request_memo(f"{model.__name__} by id")


def row_by_id(model, pk):
    """The row, looked up once for a request, or ``None``."""
    known = _known(model)
    if pk not in known:
        try:
            known[pk] = _stored(model).filter(pk=pk).first()
        except (ValueError, TypeError, OverflowError):
            known[pk] = None
    return known[pk]


class _OnRow:
    def one(self, row: Any, field: str) -> Any:
        return getattr(row, field)

    def many(self, rows: list[Any], field: str) -> list[Any]:
        """What ``field`` of ``rows``, of one model, leads to. ``one`` then asks nothing."""
        related = type(rows[0])._meta.get_field(field).related_model
        prefetch_related_objects(rows, Prefetch(field, queryset=_stored(related)))
        return [found for row in rows if (found := getattr(row, field)) is not None]


class _ById:
    def one(self, row: Any, field: str) -> Any:
        related: Any = type(row)._meta.get_field(field)
        pk = getattr(row, related.attname)
        return None if pk is None else row_by_id(related.related_model, pk)

    def many(self, rows: list[Any], field: str) -> list[Any]:
        related: Any = type(rows[0])._meta.get_field(field)
        known = _known(related.related_model)
        wanted = {getattr(row, related.attname) for row in rows} - {None}
        missing = wanted - known.keys()
        if missing:
            known.update(dict.fromkeys(missing))
            found = _stored(related.related_model).filter(pk__in=missing)
            known.update({row.pk: row for row in found})
        return [known[pk] for pk in wanted if known[pk] is not None]


ON_ROW = _OnRow()
BY_ID = _ById()

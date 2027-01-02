"""What a delete takes along, and whether all of that may go.

The right to delete a row says nothing about the rows that the database deletes with
it. Labels have a rule of their own (``labels.label_reaches_beyond``).
"""

from functools import lru_cache
from typing import Any

from django.apps import apps
from django.db import connection
from django.db.models import CASCADE, Q
from django.db.models.deletion import get_candidate_relations_to_delete
from django.db.models.expressions import RawSQL

from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.extracts.models import Datacell, Extract
from opencontractserver.shared.request_memo import deciding
from opencontractserver.types.enums import PermissionTypes as P

from . import ethical_walls
from .policies import allowed


def _cascade(model, path=(), above=()):
    """``(child, lookup)`` for all models whose rows go with those of ``model``.

    ``lookup`` leads from the child to the row that is deleted. A model is not followed
    into itself (``_only_below`` is about what is below a row). The
    rows that say which documents a run was given are among them.
    """
    relation: Any
    for relation in get_candidate_relations_to_delete(model._meta):
        child = relation.related_model
        if relation.on_delete is not CASCADE or child in (model, *above):
            continue
        lookup = (relation.field.name, *path)
        yield child, "__".join(lookup)
        yield from _cascade(child, lookup, (*above, model))


# Fields that name what a row points at, and not what it is about.
_POINTERS = {
    "annotations.CorpusReference": {"target_document", "target_corpus"},
}


# Models whose rows go with others of the same model, and who looks after that.
# ``_only_below`` is for the rest.
TREES_OF_A_SERVICE = {
    "corpuses.CorpusFolder": "corpuses/services/folders.py and lifecycle.py ask about "
    "each folder below (folder_rules.py::folder_that_has_to_stay).",
    "documents.Document": "Later versions. DocumentService.delete_documents asks about "
    "each of them, and only the last one gets into the trash.",
    "documents.DocumentPath": "The history of a path, which goes with its document.",
}


@lru_cache(maxsize=None)
def _tree_field(label: str) -> str | None:
    """The field that leads to the row above, if rows of this model go with that one."""
    model = apps.get_model(label)
    fields = [
        field.name
        for field in model._meta.concrete_fields
        if field.related_model is model and field.remote_field.on_delete is CASCADE
    ]
    if not fields or label in TREES_OF_A_SERVICE:
        return None
    (name,) = fields
    return name


def _only_below(model, lookup, pks):
    """``Q`` for the rows of ``model`` that go only because they are below one that goes
    itself. ``lookup`` leads from those to ``pks``. Nothing else asks about them.

    The database walks down the tree, because there can be a whole document below a row.
    """
    going = Q(**{f"{lookup}__in": pks})
    top, params = model._base_manager.filter(going).values("pk").query.sql_with_params()
    quoted = connection.ops.quote_name
    table, key = quoted(model._meta.db_table), quoted(model._meta.pk.column)
    above = quoted(model._meta.get_field(_tree_field(model._meta.label)).column)
    # ``UNION`` leaves out what it has found already, so this ends for a circle as well.
    below = f"""
        WITH RECURSIVE below(id) AS (
            SELECT {key} FROM {table} WHERE {above} IN ({top})
            UNION SELECT item.{key} FROM {table} item
            JOIN below ON item.{above} = below.id
        ) SELECT id FROM below"""
    return Q(pk__in=RawSQL(below, params)) & ~going


def _taken_along_by(row, lookup, pks):
    """The one of ``pks`` that a row of ``_only_below`` goes with."""
    model, field = type(row), _tree_field(row._meta.label)
    going, seen = model._base_manager.filter(**{f"{lookup}__in": pks}), {row.pk}
    while (above := getattr(row, f"{field}_id")) not in seen:
        seen.add(above)
        if found := going.filter(pk=above).values_list(lookup, flat=True).first():
            return found
        row = model._base_manager.get(pk=above)
    return pks[0]


@lru_cache(maxsize=None)
def cascade_of(label: str):
    """What goes with a row of the model called ``label``.

    ``(child, lookup, matters)`` for each model, where ``matters`` are the fields that
    name the document or the corpus that the child is about, with their models. A field
    that leads to the deleted row itself is left out: the right to delete it covers that.
    """

    def matters(child, lookup):
        left_out = {lookup, *_POINTERS.get(child._meta.label, ())}
        for field in child._meta.concrete_fields:
            if field.related_model in (Document, Corpus) and field.name not in left_out:
                yield field.name, field.related_model

    return tuple(
        (child, lookup, tuple(matters(child, lookup)))
        for child, lookup in _cascade(apps.get_model(label))
    )


@deciding()
def reaching_a_hold(user, rows):
    """One of the loaded ``rows``, of one model, that cannot be deleted without deleting a
    record of something that has to stay, or ``None``.

    That is anything about a document or a corpus that a wall keeps ``user`` from
    deleting, and any row whose own deletion a wall names. What goes only because it is
    below another row stays behind every wall. A legal hold keeps everyone from it. No query
    while walls do not apply, and no more of them for more rows.
    """

    by_pk = {row.pk: row for row in rows}
    if not by_pk:
        return None
    pks = list(by_pk)

    def closed(model):
        return ethical_walls.walled_rows(model, user, P.DELETE).values("pk")

    def kept(child, lookup, matters):
        """The IDs among ``pks`` that take such a row along."""
        records = child._base_manager.filter(**{f"{lookup}__in": pks})
        for field, matter in matters:
            if ethical_walls.applies(user, matter, P.DELETE):
                about = records.filter(**{f"{field}__in": closed(matter)})
                yield from about.values_list(lookup, flat=True)[:1]
        if ethical_walls.is_named(user, child, P.DELETE):
            named = records.filter(pk__in=closed(child))
            yield from named.values_list(lookup, flat=True)[:1]
        yield from kept_below(child, lookup)

    def kept_below(model, lookup):
        if _tree_field(model._meta.label) and ethical_walls.applies(
            user, model, P.DELETE
        ):
            walled = ethical_walls.walled_rows(model, user, P.DELETE)
            if row := walled.filter(_only_below(model, lookup, pks)).first():
                yield _taken_along_by(row, lookup, pks)

    model = type(next(iter(by_pk.values())))
    for pk in kept_below(model, "pk"):
        return by_pk[pk]
    for child, lookup, matters in cascade_of(model._meta.label):
        for pk in kept(child, lookup, matters):
            return by_pk[pk]
    return None


@deciding()
def column_reaches_beyond(user, column) -> bool:
    """Whether deleting ``column`` deletes values that are not the user's to delete.

    Theirs are those that they may delete one by one, or along with the extract.
    """
    theirs = Q(pk__in=allowed(Datacell.objects.all(), user, P.DELETE)) | Q(
        extract__in=allowed(Extract.objects.all(), user, P.DELETE)
    )
    return Datacell.objects.filter(column=column).exclude(theirs).exists()

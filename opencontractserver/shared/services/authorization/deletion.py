"""What a delete takes along, and whether all of that may go.

The right to delete a row says nothing about the rows that the database deletes with
it. Labels have a rule of their own (``labels.label_reaches_beyond``).
"""

from functools import lru_cache
from typing import Any

from django.apps import apps
from django.db.models import CASCADE, Q
from django.db.models.deletion import get_candidate_relations_to_delete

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
    into itself: what is below a row is about the same matter (``_with_those_above``). The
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
# ``_with_those_above`` does so for the rest.
TREES_OF_A_SERVICE = {
    "corpuses.CorpusFolder": "corpuses/services/folders.py and lifecycle.py ask about "
    "each folder below (corpuses.py::folder_that_has_to_stay).",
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


def _with_those_above(rows):
    """The IDs of ``rows``, and of every row that takes one of them along because it is
    further up in the same tree."""
    model, field = rows.model, _tree_field(rows.model._meta.label)
    found = new = set(rows.values_list("pk", flat=True))
    while field and new:
        above = model._base_manager.filter(pk__in=new, **{f"{field}__isnull": False})
        new = set(above.values_list(f"{field}_id", flat=True)) - found
        found = found | new
    return found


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
    deleting, and any row whose own deletion a wall names, also one below another. A legal
    hold keeps everyone from it. No query while walls do not apply, and no more of them for
    more rows.
    """

    def kept(child, matters):
        for field, matter in matters:
            if ethical_walls.applies(user, matter, P.DELETE):
                closed = ethical_walls.walled_rows(matter, user, P.DELETE)
                yield field, closed.values("pk")
        if ethical_walls.is_named(user, child, P.DELETE):
            yield "pk", named(child)

    def named(model):
        closed = ethical_walls.walled_rows(model, user, P.DELETE)
        if _tree_field(model._meta.label):
            return _with_those_above(closed)
        return closed.values("pk")

    by_pk = {row.pk: row for row in rows}
    if not by_pk:
        return None
    model = type(next(iter(by_pk.values())))
    if _tree_field(model._meta.label) and ethical_walls.is_named(user, model, P.DELETE):
        for pk in named(model) & by_pk.keys():
            return by_pk[pk]
    for child, lookup, matters in cascade_of(model._meta.label):
        for field, closed in kept(child, matters):
            records = child._base_manager.filter(
                **{f"{lookup}__in": list(by_pk), f"{field}__in": closed}
            )
            pk = records.values_list(lookup, flat=True).first()
            if pk is not None:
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

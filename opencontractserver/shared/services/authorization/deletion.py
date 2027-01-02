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


def _only_below(model, lookup, pks):
    """``{pk: one of pks}`` for the rows that go only because they are below one that goes
    itself. ``lookup`` leads from those to ``pks``. Nothing else asks about them."""
    field = _tree_field(model._meta.label)
    others = model._base_manager.exclude(**{f"{lookup}__in": pks})
    first = others.filter(**{f"{field}__{lookup}__in": pks})
    found = new = dict(first.values_list("pk", f"{field}__{lookup}"))
    while new:
        below = others.filter(**{f"{field}__in": list(new)}).exclude(pk__in=found)
        new = {pk: new[above] for pk, above in below.values_list("pk", f"{field}_id")}
        found = {**found, **new}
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
            below = _only_below(model, lookup, pks)
            if below:
                walled = closed(model).filter(pk__in=list(below))
                yield from (below[pk] for pk in walled.values_list("pk", flat=True)[:1])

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

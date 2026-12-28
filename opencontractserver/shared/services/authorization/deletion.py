"""What a delete takes along, and whether all of that may go.

The right to delete a row says nothing about the rows that the database deletes with
it. Labels have a rule of their own (``annotations.label_reaches_beyond``).
"""

from functools import lru_cache
from typing import Any

from django.apps import apps
from django.db.models import CASCADE, Q
from django.db.models.deletion import get_candidate_relations_to_delete

from opencontractserver.shared.request_memo import deciding
from opencontractserver.types.enums import PermissionTypes as P

from . import ethical_walls
from .policies import allowed


def _cascade(model, path=(), above=()):
    """``(child, lookup)`` for all models whose rows go with those of ``model``.

    ``lookup`` leads from the child to the row that is deleted. A model is not followed
    into itself: a reply or a subfolder is about the same matter as its parent. The rows
    that say which documents a run was given are among them.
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


@lru_cache(maxsize=None)
def cascade_of(label: str):
    """What goes with a row of the model called ``label``.

    ``(child, lookup, matters)`` for each model, where ``matters`` are the fields that
    name the document or the corpus that the child is about, with their models. A field
    that leads to the deleted row itself is left out: the right to delete it covers that.
    """
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document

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
def reaches_a_hold(user, row) -> bool:
    """Whether deleting ``row`` also deletes a record of something that has to stay.

    That is anything about a document or a corpus that a wall keeps ``user`` from
    deleting, and any row whose own deletion a wall names. A legal hold keeps everyone
    from it. No query while walls do not apply.
    """

    def kept(child, matters):
        for field, matter in matters:
            if ethical_walls.applies(user, matter, P.DELETE):
                yield field, ethical_walls.walled_rows(matter, user, P.DELETE)
        if ethical_walls.is_named(user, child, P.DELETE):
            yield "pk", ethical_walls.walled_rows(child, user, P.DELETE)

    return any(
        child._base_manager.filter(
            **{lookup: row.pk, f"{field}__in": closed.values("pk")}
        ).exists()
        for child, lookup, matters in cascade_of(row._meta.label)
        for field, closed in kept(child, matters)
    )


@deciding()
def column_reaches_beyond(user, column) -> bool:
    """Whether deleting ``column`` deletes values that are not the user's to delete.

    Theirs are those that they may delete one by one, or along with the extract.
    """
    from opencontractserver.extracts.models import Datacell, Extract

    theirs = Q(pk__in=allowed(Datacell.objects.all(), user, P.DELETE)) | Q(
        extract__in=allowed(Extract.objects.all(), user, P.DELETE)
    )
    return Datacell.objects.filter(column=column).exclude(theirs).exists()

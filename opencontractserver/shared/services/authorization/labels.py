"""Label sets and their labels: who reads, uses, extends and changes them.

What a public corpus shows to visitors is in ``standard.py::shown_by_public_corpus``,
because it is a part of READ on a label. Renaming and deleting one is for its author, see
``annotations/services/label_service.py``.

A corpus does something for its label set. Rights on the set itself count as well.

A public corpus shows its label set, and the labels in it, to its readers. This
adds READ for as long as the corpus is public. It never adds a write right.

A set that was made for one corpus (``LabelSet.corpus``) follows that corpus for as
long as the corpus uses it: whoever may read or edit the corpus may do the same to
the set.

An ethical wall around the corpus or the label set still applies to both.
"""

from typing import Any

from django.db.models import Exists, F, OuterRef, Q

from opencontractserver.annotations.models import Annotation, LabelSet, Relationship
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import (
    Document,
    DocumentPath,
    DocumentRelationship,
)
from opencontractserver.types.enums import PermissionTypes as P

from . import links
from .annotation_rights import MADE_BY_PEOPLE
from .annotations import copies_outside
from .ethical_walls import fence
from .rules import NOBODY, OWN_RIGHTS, For, Rule, Via
from .standard import rows_by_own_rights

FOLLOWS_CORPUS = (P.READ, P.UPDATE, P.EDIT)


class _InUse(Rule):
    """A label set that the corpus it was made for still uses."""

    def where(self, model, user, action):
        return Q(corpus__label_set=F("pk"))

    def allows(self, user, row, action):
        return row.corpus is not None and row.corpus.label_set_id == row.pk

    def facts(self):
        return frozenset({"pk"})


# What somebody may do with a label set, READ included.
RIGHTS = OWN_RIGHTS | For(FOLLOWS_CORPUS, _InUse() & Via("corpus"), NOBODY)


def label_sets(user, action):
    """The condition for the label sets on which ``user`` may do ``action``."""
    return RIGHTS.where(LabelSet, user, action) & fence(LabelSet, user, action)


def label_reaches_beyond(user, label, action):
    """Whether ``action`` on a label also acts on something the user may not touch.

    That is a label set they cannot update, or a row that carries the label. A
    new name or color takes UPDATE on the row's corpus. Parser output shows in
    every copy of its document, so there it takes UPDATE on each copy, or on the
    corpus that copy is in. Deleting a label deletes the row, so it takes the
    same rights as deleting that row, and stops at a wall around it.
    """
    editable = LabelSet.objects.filter(label_sets(user, P.UPDATE))
    if label.included_in_labelsets.exclude(pk__in=editable.values("pk")).exists():
        return True
    documents = rows_by_own_rights(Document, user, action)
    corpuses = rows_by_own_rights(Corpus, user, action)
    in_corpus = Q(corpus__in=corpuses.without_tree_fields())
    own: Any = MADE_BY_PEOPLE.where(Annotation, user, action)
    own_links: Any = links.CHANGES.where(DocumentRelationship, user, action)
    if action == P.UPDATE:
        paths = DocumentPath.objects.filter(
            document_id=OuterRef("pk"), corpus__in=corpuses.without_tree_fields()
        )
        foreign_copies = copies_outside(Q(pk__in=documents) | Q(Exists(paths)))
        own |= in_corpus | (Q(structural_set__isnull=False) & ~Exists(foreign_copies))
        own_links |= in_corpus

    def outside(model) -> Q:
        # These rules say nothing about walls around the rows themselves.
        return fence(model, user, action) if action == P.DELETE else Q()

    return any(
        model.objects.filter(**{field: label})
        .exclude(allowed & outside(model))
        .exists()
        for model, field, allowed in (
            (Annotation, "annotation_label", own),
            (Relationship, "relationship_label", own),
            (DocumentRelationship, "annotation_label", own_links),
        )
    )

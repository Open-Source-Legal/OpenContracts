"""What somebody may do with an annotation or a relationship.

Neither has rights of its own. They come from its document and its corpus, both of them,
and from the analysis or extract that made it. ``annotations.py`` says who reads it.
"""

from typing import NamedTuple

from django.db.models import Q

from opencontractserver.annotations.models import Annotation
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.shared.request_memo import deciding, request_memo
from opencontractserver.types.enums import PermissionTypes as P

from . import ethical_walls, not_found, opened
from .actions import INHERITED
from .corpuses import covered_paths
from .parents import BY_ID, row_by_id
from .roles import site_admin
from .rules import (
    ADMINISTRATOR,
    AUTHOR,
    SIGNED_IN,
    EachOf,
    For,
    Rule,
    Unwalled,
    Via,
    Where,
    Without,
    via_any,
)

# Lookups from an annotation, relationship or note to what it belongs to.
PARENTS = {"corpus": "corpus", "document": "document"}


class Rights(NamedTuple):
    read: bool = False
    create: bool = False
    update: bool = False
    delete: bool = False
    comment: bool = False


class _SharedOutput(Rule):
    """Parser output shows in every copy of its document. A wall around one of them, such
    as a legal hold, stops the correction in all."""

    def where(self, model, user, action):
        if not ethical_walls.applies(user, Document, action):
            return Q()
        walled = ethical_walls.walled_rows(Document, user, action).filter(
            structural_annotation_set__isnull=False
        )
        return ~Q(structural_set__in=walled.values("structural_annotation_set"))

    def allows(self, user, row, action):
        pk = row.structural_set_id
        return pk is None or not self._behind_walls({pk}, user, action)[pk]

    def facts(self):
        return frozenset({"structural_set_id"})

    def prepare(self, rows, user):
        sets = {row.structural_set_id for row in rows} - {None}
        if sets and site_admin(user):  # Nobody else corrects it.
            for action in INHERITED:
                self._behind_walls(sets, user, action)

    def _behind_walls(self, sets, user, action):
        """Whether a wall is around a document with one of ``sets``, by its ID."""
        if not ethical_walls.applies(user, Document, action):
            return dict.fromkeys(sets, False)
        memo = request_memo("shared output behind walls")
        if new := {pk for pk in sets if (user.pk, pk, action) not in memo}:
            walled = ethical_walls.walled_rows(Document, user, action)
            walled = walled.filter(structural_annotation_set__in=new)
            found = set(walled.values_list("structural_annotation_set_id", flat=True))
            memo.update({(user.pk, pk, action): pk in found for pk in new})
        return {pk: memo[user.pk, pk, action] for pk in sets}


_BOTH_PARENTS = Via("document", parents=BY_ID) & via_any("corpus", parents=BY_ID)

# Whoever reads the document by itself and in a corpus that is open to comments.
_IN_OPEN_COMMENTS = (
    Via("document", P.READ, BY_ID)
    & Via("corpus", P.READ, BY_ID)
    & Where("corpus__allow_comments", True, BY_ID)
)

BY_PARENTS = For([P.COMMENT], _IN_OPEN_COMMENTS | _BOTH_PARENTS, _BOTH_PARENTS)


def _opens(source, corpus):
    """The analysis or extract that made the row, for whoever may do the same to that.
    Nobody changes what they cannot open, so it takes READ on its ``corpus`` as well."""
    return Via(source, parents=BY_ID) & via_any(f"{source}__{corpus}", P.READ, BY_ID)


# As in ``source_visible``, an author has a say in the results of an analysis only.
_BY_SOURCE = (
    Without("created_by_analysis")
    | AUTHOR
    | _opens("created_by_analysis", "analyzed_corpus")
) & (Without("created_by_extract") | _opens("created_by_extract", "corpus"))

MADE_BY_PEOPLE = Where("structural", False) & BY_PARENTS & _BY_SOURCE

_REPAIRED = (
    Where("structural", True) & ADMINISTRATOR & Unwalled(**PARENTS) & _SharedOutput()
)

# An annotation or a relationship. Authors remain subject to the rights to its parents,
# also once those are gone. Parser output is for administrators to correct.
CHANGES = SIGNED_IN & EachOf(MADE_BY_PEOPLE | _REPAIRED, INHERITED)


def document_for_request(document_id):
    return row_by_id(Document, document_id)


def corpus_for_request(corpus_id):
    return row_by_id(Corpus, corpus_id)


@deciding()
def parent_rights(user, document_id, corpus_id=None):
    """What ``user`` may do with the rows people make on a document, in a corpus or not.

    Membership can supply READ only. It never satisfies a write prerequisite.
    """
    if user is None:
        return Rights()
    document = document_for_request(document_id)
    if document is None:
        return Rights()
    corpus = None
    if corpus_id is not None:
        corpus = corpus_for_request(corpus_id)
        if corpus is None:
            return Rights()

    def can(obj, action):
        return obj.user_can(user, action)

    # A path is live authority. Never cache the result of a membership test.
    if not can(document, P.READ):
        if corpus is None or not can(corpus, P.READ):
            return Rights()
        paths = covered_paths(user, corpus.pk).filter(document_id=document.pk)
        return Rights(read=paths.exists())
    read = corpus is None or can(corpus, P.READ)
    if user.is_anonymous:
        return Rights(read=read)

    place = Annotation(document_id=document.pk, corpus_id=corpus and corpus.pk)
    return Rights(
        read,
        *(
            BY_PARENTS.allows(user, place, action)
            for action in (P.CREATE, P.UPDATE, P.DELETE, P.COMMENT)
        ),
    )


def view_rights(user, document_id, corpus_id=None):
    """``parent_rights`` for a view of a document that somebody asks for by ID, in a corpus
    or by itself. The audit trail finds out which of the two they cannot read."""
    rights = parent_rights(user, document_id, corpus_id)
    if not rights.read:
        not_found(user, Document, document_id)
        not_found(user, Corpus, corpus_id)
    else:
        opened(user, Document, document_id)
        opened(user, Corpus, corpus_id)
    return rights

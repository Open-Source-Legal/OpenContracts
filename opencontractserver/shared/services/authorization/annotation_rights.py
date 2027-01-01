"""What somebody may do with an annotation or a relationship.

Neither has rights of its own. They come from its document and its corpus, both of them,
and from the analysis or extract that made it. ``annotations.py`` has the same for lists.
"""

from typing import NamedTuple

from django.db.models import Q

from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.shared.request_memo import deciding, request_memo
from opencontractserver.types.enums import PermissionTypes as P

from . import ethical_walls, not_found, opened
from .actions import INHERITED, allows, components
from .corpuses import covered_paths
from .roles import is_creator, site_admin
from .sources import source_visible
from .standard import authorized_rows, readable_rows

# Lookups from an annotation, relationship or note to what it belongs to.
PARENTS = {"corpus": "corpus", "document": "document"}


class Rights(NamedTuple):
    read: bool = False
    create: bool = False
    update: bool = False
    delete: bool = False
    comment: bool = False

    def permits(self, action):
        granted = {
            p
            for p, enabled in zip(
                (P.READ, P.CREATE, P.UPDATE, P.DELETE, P.COMMENT), self
            )
            if enabled
        }
        return allows(granted, action, all_actions=INHERITED)


def _by_id(model):
    return request_memo(f"{model.__name__} by id")


def _fetch(rows, pk):
    cache = _by_id(rows.model)
    if pk not in cache:
        try:
            cache[pk] = rows.get(pk=pk)
        except (rows.model.DoesNotExist, ValueError, TypeError, OverflowError):
            cache[pk] = None
    return cache[pk]


def _documents():
    return Document.objects.select_related("structural_annotation_set")


def _corpuses():
    return without_tree_walk(Corpus.objects.all())


def _sources(model, field):
    """The analyses or extracts that ``field`` of an annotation or relationship names."""
    return model._meta.get_field(field).related_model._base_manager.all()


def document_for_request(document_id):
    return _fetch(_documents(), document_id)


def corpus_for_request(corpus_id):
    return _fetch(_corpuses(), corpus_id)


def parents_for_request(rows, field):
    """What ``field`` of all ``rows`` leads to, in one query for each request.

    For "document" and "corpus" that is what the two functions above find. What a row
    carries is not used: it may have been loaded before the last change.
    """
    if field in PARENTS:
        parents = {"document": _documents, "corpus": _corpuses}[field]()
    else:
        parents = _sources(type(rows[0]), field)
    cache = _by_id(parents.model)
    wanted = {getattr(row, f"{field}_id") for row in rows} - {None}
    missing = wanted - cache.keys()
    if missing:
        cache.update(dict.fromkeys(missing))
        cache.update({parent.pk: parent for parent in parents.filter(pk__in=missing)})
    return [cache[pk] for pk in wanted]


@deciding()
def parent_rights(user, document_id, corpus_id=None):
    """Membership can supply READ only. It never satisfies a write prerequisite."""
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

    def both(action):
        return can(document, action) and (corpus is None or can(corpus, action))

    comment = read if corpus and corpus.allow_comments else both(P.COMMENT)
    return Rights(read, both(P.CREATE), both(P.UPDATE), both(P.DELETE), comment)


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


def allowed_by_parents(user, action) -> Q:
    """The rows people made to which ``user`` may do ``action``, which is not READ.

    ``can_change_row`` for many of them. Walls around the rows themselves are up to
    ``policies``.
    """
    in_corpus = Q(corpus__in=authorized_rows(Corpus, user, action))
    parents = Q(document__in=authorized_rows(Document, user, action)) & (
        Q(corpus__isnull=True) | in_corpus
    )
    if action == P.COMMENT:
        open_to_comments = readable_rows(Corpus, user).filter(allow_comments=True)
        parents |= Q(
            document__in=readable_rows(Document, user), corpus__in=open_to_comments
        )
    return Q(structural=False) & parents & source_visible(user, action)


def changeable(rows, user, action):
    """``can_change_row`` for ``rows`` that ``user`` can read, as a query."""
    wanted = components(action, all_actions=INHERITED)
    if not user.is_authenticated or not wanted <= INHERITED:
        return rows.none()
    for each in wanted - {P.READ}:
        rows = rows.filter(repairable(user, each) | allowed_by_parents(user, each))
    return rows


def repairable(user, action) -> Q:
    """The parser output that ``user`` may correct: all of it for superusers.

    It shows in every copy of its document, so a wall around one of them stops the
    correction. A legal hold does the same.
    """
    if not site_admin(user):
        return Q(pk__in=[])
    walled = ethical_walls.walled_rows(Document, user, action).filter(
        structural_annotation_set__isnull=False
    )
    return (
        Q(structural=True)
        & ethical_walls.scope_fence(user, action, **PARENTS)
        & ~Q(structural_set__in=walled.values("structural_annotation_set"))
    )


def repairs_structure(user, row, action) -> bool:
    if not (row.structural and site_admin(user)):
        return False
    parents = (type(row)._meta.get_field(name) for name in PARENTS)
    if not any(
        ethical_walls.applies(user, parent.related_model, action) for parent in parents
    ):
        return True
    memo = request_memo("structure to repair")
    place = (row.document_id, row.corpus_id, row.structural_set_id)
    key = (user.pk, *place, action.value)
    if key not in memo:
        rows = type(row)._base_manager.filter(repairable(user, action), pk=row.pk)
        memo[key] = rows.exists()
    return memo[key]


def what_decides(row):
    """Everything about a row that ``can_change_row`` goes by."""
    return (
        row.document_id,
        row.corpus_id,
        row.structural,
        row.structural_set_id,
        row.creator_id,
        row.created_by_analysis_id,
        row.created_by_extract_id,
    )


def can_change_row(user, row, action):
    """Any action but READ, on an annotation or a relationship.

    Authors remain subject to parent permissions, including after revocation.
    """
    wanted = components(action, all_actions=INHERITED)
    if not user.is_authenticated or not wanted <= INHERITED:
        return False
    if row.structural:
        return repairs_structure(user, row, action)
    made_by = {"created_by_extract": row.created_by_extract_id}
    # As in ``source_visible``, an author has a say in the results of an analysis only.
    if not is_creator(user, row):
        made_by["created_by_analysis"] = row.created_by_analysis_id
    for field, pk in made_by.items():
        if pk is not None:
            source = _fetch(_sources(type(row), field), pk)
            if source is None or not all(source.user_can(user, x) for x in wanted):
                return False
    # Membership in the corpus supplies READ only, so nobody needs to look it up.
    document = document_for_request(row.document_id)
    if document is None or not document.user_can(user, P.READ):
        return False
    return parent_rights(user, row.document_id, row.corpus_id).permits(action)

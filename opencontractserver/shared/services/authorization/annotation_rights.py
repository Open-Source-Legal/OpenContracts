"""What somebody may do with an annotation or a relationship.

Neither has rights of its own. They come from its document and its corpus, both of them,
and from the analysis or extract that made it. ``annotations.py`` has the same for lists.
"""

from typing import NamedTuple

from django.db.models import BooleanField, Case, Q, Value, When

from opencontractserver.annotations.models import Annotation
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.shared.request_memo import deciding, request_memo
from opencontractserver.types.enums import PermissionTypes as P

from . import ethical_walls, not_found
from .actions import INHERITED, allows, components
from .corpuses import active_paths, covered_paths
from .roles import site_admin
from .sources import source_allows, source_visible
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


def document_for_request(document_id):
    return _fetch(_documents(), document_id)


def corpus_for_request(corpus_id):
    return _fetch(_corpuses(), corpus_id)


def parents_for_request(rows, field):
    """What the two functions above find for all ``rows``, in one query.

    ``field`` is "document" or "corpus". A parent that a row carries is not used: it
    may have been loaded before the last change.
    """
    parents = {"document": _documents, "corpus": _corpuses}[field]()
    cache = _by_id(parents.model)
    wanted = {getattr(row, f"{field}_id") for row in rows} - {None}
    missing = wanted - cache.keys()
    if missing:
        cache.update(dict.fromkeys(missing))
        cache.update({parent.pk: parent for parent in parents.filter(pk__in=missing)})
    return [cache[pk] for pk in wanted]


@deciding()
def parent_rights(
    user,
    document_id,
    corpus_id=None,
    *,
    filed=None,
):
    """Membership can supply READ only. It never satisfies a write prerequisite.

    ``filed`` tells whether the corpus holds the document now, if the caller knows.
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
        if filed is None:
            paths = covered_paths(user, corpus.pk).filter(document_id=document.pk)
            return Rights(read=paths.exists())
        walled = ethical_walls.walled(user, document, P.READ)
        return Rights(read=filed and not walled)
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
    return rights


def may_change(user, action) -> Q:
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
        rows = rows.filter(repairable(user, each) | may_change(user, each))
    return rows


def project_rights(
    user, read, create, update, delete, comment, *, live=True, model=Annotation
):
    """Legacy GraphQL flags on document-scoped annotation and relationship rows.

    They say what ``policies.can`` does, except CREATE, which is about the document
    and not about the row. A document that is no longer ``live`` in the corpus shows
    its past, which nobody changes.
    """

    def write_flag(action, parents_allow):
        if not live:
            return Value(False)
        # The same row can be readable but locked by its analysis or extract.
        # Compute the flags with subqueries, without issuing a check per row.
        allowed = source_visible(user, action) if parents_allow else Value(False)
        fence = ethical_walls.fence(model, user, action)
        return Case(
            *([When(~fence, then=Value(False))] if fence else []),
            When(repairable(user, action), then=Value(True)),
            When(structural=True, then=Value(False)),
            default=allowed,
            output_field=BooleanField(),
        )

    return dict(
        _can_read=Value(read),
        _can_create=Value(create and live),
        _can_update=write_flag(P.UPDATE, update),
        _can_delete=write_flag(P.DELETE, delete),
        _can_comment=write_flag(P.COMMENT, comment),
    )


def row_rights(row, user):
    """Effective grants for authorized rows returned without a queryset projection.

    This includes mutation payloads. Walls grants on an annotation do not
    confer write permission on its parents.
    """
    if row.document_id is None and not row.structural:
        return Rights()
    shows_now = _shows_now(row)
    parents = (
        Rights()
        if row.document_id is None
        else parent_rights(user, row.document_id, row.corpus_id, filed=shows_now)
    )
    if row.document_id is None or (row.structural and row.corpus_id is None):
        # Whoever got this row can read its document, perhaps through a corpus that
        # the row does not name.
        parents = parents._replace(read=True)
    if not (parents.read and shows_now):
        return Rights(read=parents.read)
    asks_more = row.created_by_analysis_id or row.created_by_extract_id
    changes = {}
    for verb, action in _ROW_ACTIONS.items():
        held = getattr(parents, verb)
        if row.structural or (held and asks_more):
            held = can_change_row(user, row, action)
        changes[verb] = held and not ethical_walls.walled(user, row, action)
    return parents._replace(**changes)


# The actions whose answer depends on the row, and not on its parents alone.
_ROW_ACTIONS = {"update": P.UPDATE, "delete": P.DELETE, "comment": P.COMMENT}


def _shows_now(row) -> bool:
    """Whether the corpus of ``row`` still holds this version of its document.

    For flags only, so the request may remember it. A check asks again.
    """
    if row.document_id is None or row.corpus_id is None:
        return True
    memo = request_memo("documents shown now")
    key = (row.document_id, row.corpus_id)
    if key not in memo:
        memo.update(_shown_now([row]))
    return memo[key]


def _shown_now(rows) -> dict:
    """Which of the documents of ``rows`` are in the corpuses of ``rows`` now."""
    pairs = {(row.document_id, row.corpus_id) for row in rows}
    paths = active_paths({corpus for _, corpus in pairs if corpus is not None}).filter(
        document_id__in={document for document, _ in pairs if document is not None}
    )
    found = set(paths.values_list("document_id", "corpus_id"))
    return {pair: pair in found for pair in pairs}


def remember_page(rows):
    """Load once what a page of rows asks about itself, and keep what came with it."""
    for name in PARENTS:
        # Most pages have just been loaded along with these.
        field = type(rows[0])._meta.get_field(name)
        carried = [getattr(row, name) for row in rows if field.is_cached(row)]
        found = {parent.pk: parent for parent in carried if parent is not None}
        _by_id(field.related_model).update(found)
    request_memo("documents shown now").update(_shown_now(rows))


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


def can_change_row(user, row, action):
    """Any action but READ, on an annotation or a relationship.

    Authors remain subject to parent permissions, including after revocation.
    """
    wanted = components(action, all_actions=INHERITED)
    if not user.is_authenticated or not wanted <= INHERITED:
        return False
    if row.structural:
        return repairs_structure(user, row, action)
    # As in ``source_visible``, an author has a say in the results of an analysis only.
    analysis = None if row.creator_id == user.pk else row.created_by_analysis
    for source in (analysis, row.created_by_extract):
        if source and not all(source_allows(user, source, x) for x in wanted):
            return False
    # Membership in the corpus supplies READ only, so nobody needs to look it up.
    document = document_for_request(row.document_id)
    if document is None or not document.user_can(user, P.READ):
        return False
    return parent_rights(user, row.document_id, row.corpus_id).permits(action)

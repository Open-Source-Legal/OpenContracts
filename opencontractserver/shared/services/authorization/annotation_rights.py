"""What somebody may do with an annotation or a relationship.

Neither has rights of its own. They come from its document and its corpus, both of them,
and from the analysis or extract that made it. ``annotations.py`` has the same for lists.
"""

from typing import NamedTuple

from django.db import transaction
from django.db.models import BooleanField, Case, Q, Value, When

from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.shared.grant_cache import GrantSnapshot, grant_revision
from opencontractserver.shared.request_memo import deciding, request_memo
from opencontractserver.types.enums import PermissionTypes as P

from . import ethical_walls, not_found
from .actions import INHERITED, allows
from .corpuses import active_paths, covered_paths
from .roles import site_admin
from .sources import source_visible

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


def view_refused(user, document_id, corpus_id=None):
    """For a view of a document, in a corpus or by itself, that asked ``parent_rights``
    and got no READ. The audit trail finds out which of the two they cannot read."""
    not_found(user, Document, document_id)
    if corpus_id is not None:
        not_found(user, Corpus, corpus_id)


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
    if user.is_anonymous:
        return Rights(read=corpus is None or corpus.is_public)

    def both(action):
        return can(document, action) and (corpus is None or can(corpus, action))

    def compute():
        read = corpus is None or can(corpus, P.READ)
        comment = read if corpus and corpus.allow_comments else both(P.COMMENT)
        return Rights(read, both(P.CREATE), both(P.UPDATE), both(P.DELETE), comment)

    key = (user.pk, document_id, corpus_id)
    cache = request_memo("annotation rights")
    connection = transaction.get_connection(document._state.db)
    if key in cache:
        snapshots, rights = cache[key]
        if all(snapshot.valid(connection) for snapshot in snapshots):
            return rights
    snapshots = [
        GrantSnapshot(connection, grant_revision(obj, user.pk), user_id=user.pk)
        for obj in (document, corpus)
        if obj is not None
    ]
    rights = compute()
    cache[key] = snapshots, rights
    return rights


def project_rights(user, read, create, update, delete, comment, *, live=True):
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
        return Case(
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
    if row.structural or row.created_by_analysis_id or row.created_by_extract_id:
        changes = {
            verb: can_change_row(user, row, action)
            for verb, action in _ROW_ACTIONS.items()
            if row.structural or getattr(parents, verb)
        }
        return parents._replace(**changes)
    return parents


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
    if not user.is_authenticated:
        return False
    if row.structural:
        return repairs_structure(user, row, action)
    if row.creator_id != user.pk or action in (P.PUBLISH, P.PERMISSION):
        for field in ("created_by_analysis", "created_by_extract"):
            if getattr(row, field + "_id") is None:
                continue
            if not getattr(row, field).user_can(user, action):
                return False
    # Membership in the corpus supplies READ only, so nobody needs to look it up.
    document = document_for_request(row.document_id)
    if document is None or not document.user_can(user, P.READ):
        return False
    return parent_rights(user, row.document_id, row.corpus_id).permits(action)

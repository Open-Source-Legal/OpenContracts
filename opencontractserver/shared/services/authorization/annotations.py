"""Rights inherited by annotations, relationships and document metadata."""

from typing import NamedTuple

from django.db import transaction
from django.db.models import BooleanField, Case, Exists, OuterRef, Q, Value, When

from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.shared.grant_cache import GrantSnapshot, grant_revision
from opencontractserver.shared.QuerySets import is_live
from opencontractserver.shared.request_memo import deciding, request_memo
from opencontractserver.types.enums import PermissionTypes as P

from . import ethical_walls, log_attempt
from .actions import INHERITED, allows
from .corpuses import (
    active_paths,
    covered_by_row_corpus,
    covered_paths,
    reachable_paths,
    shown_in,
)
from .roles import is_creator, site_admin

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


def _by_id(model, context):
    return request_memo(context, f"{model.__name__} by id")


def _fetch(rows, pk, context):
    cache = _by_id(rows.model, context)
    if pk not in cache:
        try:
            cache[pk] = rows.get(pk=pk)
        except (rows.model.DoesNotExist, ValueError, TypeError, OverflowError):
            cache[pk] = None
    return cache[pk]


def _documents():
    from opencontractserver.documents.models import Document

    return Document.objects.select_related("structural_annotation_set")


def _corpuses():
    from opencontractserver.corpuses.models import Corpus

    return without_tree_walk(Corpus.objects.all())


def document_for_request(document_id, context):
    return _fetch(_documents(), document_id, context)


def corpus_for_request(corpus_id, context):
    return _fetch(_corpuses(), corpus_id, context)


def parents_for_request(rows, field, context):
    """What the two functions above find for all ``rows``, in one query.

    ``field`` is "document" or "corpus". A parent that a row carries is not used: it
    may have been loaded before the last change.
    """
    parents = {"document": _documents, "corpus": _corpuses}[field]()
    cache = _by_id(parents.model, context)
    wanted = {getattr(row, f"{field}_id") for row in rows} - {None}
    missing = wanted - cache.keys()
    if missing:
        cache.update(dict.fromkeys(missing))
        cache.update({parent.pk: parent for parent in parents.filter(pk__in=missing)})
    return [cache[pk] for pk in wanted]


def creation_paths(user, corpus_pk):
    """Annotation creation requires independent document READ and corpus READ + CREATE."""
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document, DocumentPath

    from .standard import authorized_rows, readable_rows

    if not getattr(user, "is_authenticated", False):
        return DocumentPath.objects.none()
    return active_paths(corpus_pk).filter(
        document__in=readable_rows(Document, user),
        corpus__in=authorized_rows(Corpus, user, P.CREATE),
    )


def can_use_label(user, corpus, label_pk):
    """Allow a readable label or one supplied by the authorized corpus."""
    from opencontractserver.annotations.models import AnnotationLabel

    from .labels import supplied_by_label_set
    from .standard import readable

    allowed = readable(AnnotationLabel, user)
    if corpus is not None and corpus.label_set_id is not None:
        allowed |= supplied_by_label_set(user, corpus.label_set_id)
    try:
        return AnnotationLabel.objects.filter(allowed, pk=label_pk).exists()
    except (TypeError, ValueError, OverflowError):
        return False


def _copies_outside(allowed: Q):
    """Of a row that all copies of a document share: the copies not in ``allowed``."""
    from opencontractserver.documents.models import Document

    return Document.objects.filter(
        structural_annotation_set_id=OuterRef("structural_set_id")
    ).exclude(allowed)


def label_reaches_beyond(user, label, action):
    """Whether ``action`` on a label also acts on something the user may not touch.

    That is a label set they cannot update, or a row that carries the label. A
    new name or color takes UPDATE on the row's corpus. Parser output shows in
    every copy of its document, so there it takes UPDATE on each copy, or on the
    corpus that copy is in. Deleting a label deletes the row, so it takes the
    same rights as deleting that row.
    """
    from opencontractserver.annotations.models import (
        Annotation,
        LabelSet,
        Relationship,
    )
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import (
        Document,
        DocumentPath,
        DocumentRelationship,
    )

    from .labels import label_sets
    from .sources import source_visible
    from .standard import authorized_rows

    editable = LabelSet.objects.filter(label_sets(user, P.UPDATE))
    if label.included_in_labelsets.exclude(pk__in=editable.values("pk")).exists():
        return True
    documents = authorized_rows(Document, user, action)
    corpuses = authorized_rows(Corpus, user, action)
    in_corpus = Q(corpus__in=corpuses.without_tree_fields())
    in_scope = in_corpus | Q(corpus__isnull=True)
    own = in_scope & Q(structural=False, document__in=documents)
    own &= source_visible(user, action)
    own_links = in_scope & Q(source_document__in=documents)
    own_links &= Q(target_document__in=documents)
    if action == P.UPDATE:
        paths = DocumentPath.objects.filter(
            document_id=OuterRef("pk"), corpus__in=corpuses.without_tree_fields()
        )
        foreign_copies = _copies_outside(Q(pk__in=documents) | Q(Exists(paths)))
        own |= in_corpus | (Q(structural_set__isnull=False) & ~Exists(foreign_copies))
        own_links |= in_corpus
    return any(
        model.objects.filter(**{field: label}).exclude(allowed).exists()
        for model, field, allowed in (
            (Annotation, "annotation_label", own),
            (Relationship, "relationship_label", own),
            (DocumentRelationship, "annotation_label", own_links),
        )
    )


def _about(document) -> Q:
    """Rows on ``document``, and on the parser output it shares with its copies."""
    rows = Q(document_id=document.pk)
    if document.structural_annotation_set_id is not None:
        rows |= Q(
            document__isnull=True,
            structural=True,
            structural_set_id=document.structural_annotation_set_id,
        )
    return rows


def valid_endpoints(user, document, corpus, ids):
    """A relationship may link visible annotations in its own document scope."""
    from opencontractserver.annotations.models import Annotation

    if document is None or corpus is None:
        return False
    ids = set(ids)
    visible = Annotation.objects.visible_to_user(user).filter(
        _about(document), shown_in(corpus.pk), pk__in=ids
    )
    return visible.count() == len(ids)


def creation_parents(
    user,
    corpus_pk: int | str,
    document_pk: int | str,
    *,
    request=None,
):
    """Load both authorized parents in one query, without document fan-outs.

    A refusal is recorded on the document, whichever of the two is the reason.
    """
    from opencontractserver.documents.models import Document

    try:
        path = (
            creation_paths(user, corpus_pk)
            .filter(document_id=document_pk)
            .select_related("document", "corpus")
            .first()
        )
    except (ValueError, TypeError, OverflowError):
        return None
    if path is None:
        filed = active_paths(corpus_pk).values("document_id")
        among = Document.objects.filter(pk__in=filed)
        log_attempt(user, Document, document_pk, P.CREATE, among=among)
        return None
    return path.document, path.corpus


def parent_rights(
    user,
    document_id,
    corpus_id=None,
    context=None,
    *,
    include_group_permissions=True,
    filed=None,
):
    """Membership can supply READ only. It never satisfies a write prerequisite.

    ``filed`` tells whether the corpus holds the document now, if the caller knows.
    """
    if user is None:
        return Rights()
    document = document_for_request(document_id, context)
    if document is None:
        return Rights()
    corpus = None
    if corpus_id is not None:
        corpus = corpus_for_request(corpus_id, context)
        if corpus is None:
            return Rights()

    def can(obj, action):
        return obj.user_can(
            user,
            action,
            request=context,
            include_group_permissions=include_group_permissions,
        )

    # A path is live authority. Never cache the result of a membership test.
    if not can(document, P.READ):
        if corpus is None or not can(corpus, P.READ):
            return Rights()
        if filed is None:
            paths = covered_paths(user, corpus.pk).filter(document_id=document.pk)
            return Rights(read=paths.exists())
        walled = ethical_walls.walled(user, document, P.READ, request=context)
        return Rights(read=filed and not walled)
    if user.is_anonymous:
        return Rights(read=corpus is None or corpus.is_public)

    def both(action):
        return can(document, action) and (corpus is None or can(corpus, action))

    def compute():
        read = corpus is None or can(corpus, P.READ)
        comment = read if corpus and corpus.allow_comments else both(P.COMMENT)
        return Rights(read, both(P.CREATE), both(P.UPDATE), both(P.DELETE), comment)

    if context is None or not include_group_permissions:
        return compute()
    key = (user.pk, document_id, corpus_id)
    cache = request_memo(context, "annotation rights")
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

    from .sources import source_visible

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


def row_rights(row, user, context):
    """Effective grants for authorized rows returned without a queryset projection.

    This includes mutation payloads. Walls grants on an annotation do not
    confer write permission on its parents.
    """
    if row.document_id is None and not row.structural:
        return Rights()
    shows_now = _shows_now(row, context)
    parents = (
        Rights()
        if row.document_id is None
        else parent_rights(
            user, row.document_id, row.corpus_id, context, filed=shows_now
        )
    )
    if row.document_id is None or (row.structural and row.corpus_id is None):
        # Whoever got this row can read its document, perhaps through a corpus that
        # the row does not name.
        parents = parents._replace(read=True)
    if not (parents.read and shows_now):
        return Rights(read=parents.read)
    if row.structural or row.created_by_analysis_id or row.created_by_extract_id:
        changes = {
            verb: can_change_row(user, row, action, request=context)
            for verb, action in _ROW_ACTIONS.items()
            if row.structural or getattr(parents, verb)
        }
        return parents._replace(**changes)
    return parents


# The actions whose answer depends on the row, and not on its parents alone.
_ROW_ACTIONS = {"update": P.UPDATE, "delete": P.DELETE, "comment": P.COMMENT}


def _shows_now(row, context) -> bool:
    """Whether the corpus of ``row`` still holds this version of its document.

    For flags only, so the request may remember it. A check asks again.
    """
    if row.document_id is None or row.corpus_id is None:
        return True
    memo = request_memo(context, "documents shown now")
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


def load_for_flags(rows, user, context):
    """Load once what ``row_rights`` would look up for each of ``rows``."""
    from .policies import load_for_checks

    for name in PARENTS:
        # Most pages have just been loaded along with these.
        field = type(rows[0])._meta.get_field(name)
        carried = [getattr(row, name) for row in rows if field.is_cached(row)]
        found = {parent.pk: parent for parent in carried if parent is not None}
        _by_id(field.related_model, context).update(found)
    with deciding(context):
        load_for_checks(rows, user, INHERITED)
    request_memo(context, "documents shown now").update(_shown_now(rows))


def repairable(user, action) -> Q:
    """The parser output that ``user`` may correct: all of it for superusers.

    It shows in every copy of its document, so a wall around one of them stops the
    correction. A legal hold does the same.
    """
    from opencontractserver.documents.models import Document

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


def repairs_structure(user, row, action, *, request=None) -> bool:
    if not (row.structural and site_admin(user)):
        return False
    parents = (type(row)._meta.get_field(name) for name in PARENTS)
    if not any(
        ethical_walls.applies(user, parent.related_model, action) for parent in parents
    ):
        return True
    memo = request_memo(request, "structure to repair")
    place = (row.document_id, row.corpus_id, row.structural_set_id)
    key = (user.pk, *place, action.value)
    if key not in memo:
        rows = type(row)._base_manager.filter(repairable(user, action), pk=row.pk)
        memo[key] = rows.exists()
    return memo[key]


def can_change_row(user, row, action, *, include_group_permissions=True, request=None):
    """Any action but READ, on an annotation or a relationship.

    Authors remain subject to parent permissions, including after revocation.
    """
    if not user.is_authenticated:
        return False
    if row.structural:
        return repairs_structure(user, row, action, request=request)
    if row.creator_id != user.pk or action in (P.PUBLISH, P.PERMISSION):
        for field in ("created_by_analysis", "created_by_extract"):
            if getattr(row, field + "_id") is None:
                continue
            if not getattr(row, field).user_can(
                user,
                action,
                include_group_permissions=include_group_permissions,
                request=request,
            ):
                return False
    # Membership in the corpus supplies READ only, so nobody needs to look it up.
    document = document_for_request(row.document_id, request)
    if document is None or not document.user_can(user, P.READ, request=request):
        return False
    rights = parent_rights(
        user,
        row.document_id,
        row.corpus_id,
        request,
        include_group_permissions=include_group_permissions,
    )
    return rights.permits(action)


def document_rows(
    model, document, corpus_id, user, *, structural=None, analysis_id=None
):
    """Scope annotations and relationships to one document and its structural set."""
    from .sources import source_visible, visible_analyses_for

    if ethical_walls.walled(user, document, P.READ):
        return model.objects.none()
    if corpus_id is None:
        from opencontractserver.corpuses.models import Corpus

        from .standard import readable_rows

        scope = Q(corpus__isnull=True) | Q(corpus__in=readable_rows(Corpus, user))
        scope &= Q(structural=True)
    else:
        scope = shown_in(corpus_id)
    rows = model.objects.filter(_about(document), scope, source_visible(user))
    if structural is not None:
        rows = rows.filter(structural=structural)
    if not analysis_id:
        return rows.filter(analysis__isnull=True)
    return rows.filter(analysis__in=visible_analyses_for(user).filter(pk=analysis_id))


def corpus_rows(model, user, corpus_id):
    """What is on the live documents of this corpus, for whoever can read it."""
    from opencontractserver.documents.models import Document

    from .corpuses import documents_in_corpus
    from .sources import source_visible

    documents = documents_in_corpus(Document.objects.all(), user, corpus_id)
    on_document = Q(document_id__in=documents) | Q(
        structural=True,
        document__isnull=True,
        structural_set_id__in=documents.values("structural_annotation_set_id"),
    )
    return model.objects.filter(on_document, shown_in(corpus_id), source_visible(user))


def attached_corpus_annotations(user, corpus_id):
    """For the badges and counts of a corpus that ``user`` can read.

    A row that a person made outside of any corpus takes READ on the document itself.
    """
    from opencontractserver.annotations.models import Annotation
    from opencontractserver.documents.models import Document

    from .sources import source_visible
    from .standard import readable_rows

    return Annotation.objects.filter(
        ethical_walls.scope_fence(user, document="document"),
        shown_in(corpus_id)
        | Q(
            corpus__isnull=True,
            document__in=readable_rows(Document, user),
        ),
        source_visible(user),
        is_live("document__path_records__"),
        document__path_records__corpus_id=corpus_id,
    )


def shared_structure(user):
    """Parser output that all copies of a document share, where one can be read."""
    from opencontractserver.documents.models import Document

    from .standard import readable_rows

    copies = readable_rows(Document, user).filter(
        structural_annotation_set_id=OuterRef("structural_set_id")
    )
    return Q(document__isnull=True, structural=True) & Exists(copies)


def structure_in_a_corpus(user):
    """Parser output that belongs to no corpus, on a document in a readable one.

    It has the rights of its document, and those can come from the corpus.
    """
    paths = reachable_paths(user)
    sets = paths.filter(document__structural_annotation_set__isnull=False)
    # Not correlated, so that a count over all annotations looks this up once.
    return Q(structural=True, corpus__isnull=True) & (
        Q(document_id__in=paths.values("document_id"))
        | Q(
            document__isnull=True,
            structural_set_id__in=sets.values("document__structural_annotation_set_id"),
        )
    )


def browse_annotations(rows, user):
    """Global browse uses correlated EXISTS to keep one result per row without DISTINCT."""
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document

    from .corpuses import without_deleted_documents
    from .sources import source_visible
    from .standard import readable_rows

    documents = readable_rows(Document, user)
    direct = Q(Exists(documents.filter(pk=OuterRef("document_id"))))
    structure = shared_structure(user) | structure_in_a_corpus(user)
    corpus = Q(corpus__isnull=True) | Exists(
        readable_rows(Corpus, user).filter(pk=OuterRef("corpus_id"))
    )
    allowed = without_deleted_documents(rows).filter(corpus)
    if not getattr(user, "is_authenticated", False):
        return allowed.filter(direct | structure, structural=True)
    return allowed.filter(
        direct | structure | covered_by_row_corpus(user), source_visible(user)
    )


def browse_relationships(rows, user):
    from opencontractserver.corpuses.models import Corpus

    from .corpuses import without_deleted_documents
    from .sources import source_visible
    from .standard import readable_rows

    corpus = Q(corpus__isnull=True) | Q(corpus__in=readable_rows(Corpus, user))
    return without_deleted_documents(rows).filter(
        readable_parents(user)
        | (shared_structure(user) & corpus)
        | structure_in_a_corpus(user),
        source_visible(user),
    )


def readable_feedback(model, user):
    """Its own rights, or READ on the annotation. Keep that lookup correlated.

    All copies of a file share its parser output, and a review of that does not say on
    which copy it was written. So it shows only to people with READ on each of them.
    """
    from opencontractserver.annotations.models import Annotation
    from opencontractserver.documents.models import Document

    from .standard import readable, readable_rows

    document = readable_rows(Document, user).filter(pk=OuterRef("pk"))
    annotation = Annotation.objects.visible_to_user(user).filter(
        Q(document__isnull=False) | ~Exists(_copies_outside(Q(Exists(document)))),
        pk=OuterRef("commented_annotation_id"),
    )
    return readable(model, user) | Exists(annotation)


def readable_parents(user, *, include_groups=True):
    """A relationship requires current access to both parents."""
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document

    from .standard import readable_rows

    def visible(model):
        return readable_rows(model, user, include_groups=include_groups)

    return (Q(document__in=visible(Document)) | covered_by_row_corpus(user)) & (
        Q(corpus__isnull=True) | Q(corpus__in=visible(Corpus))
    )


def readable_notes(user, *, include_groups=True):
    from opencontractserver.annotations.models import Note

    allowed = readable_parents(user, include_groups=include_groups)
    if getattr(user, "is_authenticated", False):
        # Authors keep their own notes, but not inside a walled-off matter.
        allowed |= Q(creator=user) & ethical_walls.scope_fence(user, **PARENTS)
    else:
        allowed &= Q(is_public=True)
    return allowed & ethical_walls.fence(Note, user)


def note_revisions(rows, user):
    from opencontractserver.annotations.models import Note

    return rows.filter(note__in=Note.objects.filter(readable_notes(user)))


def can_access_note(
    user, note, action, *, include_group_permissions=True, request=None
):
    from opencontractserver.shared.user_can_mixin import resolve_user_for_user_can

    user = resolve_user_for_user_can(user)
    if user is None:
        return False
    if ethical_walls.walled(user, note, action, request=request):
        return False
    if user.is_authenticated and is_creator(user, note):
        # A legal hold on the document or corpus leaves READ, and nothing else.
        return not ethical_walls.scope_walled(user, note, action, **PARENTS)
    if action == P.READ:
        return (
            type(note)
            .objects.filter(
                readable_notes(user, include_groups=include_group_permissions),
                pk=note.pk,
            )
            .exists()
        )
    if not user.is_authenticated:
        return False
    # Note writes deliberately do not inherit the corpus open-comment option.
    if note.document_id is None:
        return False
    return all(
        parent.user_can(
            user,
            action,
            include_group_permissions=include_group_permissions,
            request=request,
        )
        for parent in (note.document, note.corpus)
        if parent is not None
    )

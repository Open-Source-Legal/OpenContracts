"""Rights inherited by annotations, relationships and document metadata."""

from typing import Any, NamedTuple

from django.db import transaction
from django.db.models import BooleanField, Case, Q, Value, When

from opencontractserver.shared.grant_cache import GrantSnapshot, grant_revision
from opencontractserver.types.enums import PermissionTypes as P

from . import ethical_walls
from .actions import INHERITED, allows
from .corpuses import active_paths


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


def _fetch(rows, pk, context, attribute):
    cache: dict[Any, Any] | None = getattr(context, attribute, None)
    if cache is None:
        cache = {}
        if context is not None:
            setattr(context, attribute, cache)
    if pk not in cache:
        try:
            cache[pk] = rows.get(pk=pk)
        except (rows.model.DoesNotExist, ValueError, TypeError, OverflowError):
            cache[pk] = None
    return cache[pk]


def document_for_request(document_id, context):
    from opencontractserver.documents.models import Document

    return _fetch(
        Document.objects.select_related("structural_annotation_set"),
        document_id,
        context,
        "_document_instance_cache",
    )


def corpus_for_request(corpus_id, context):
    from opencontractserver.corpuses.models import Corpus

    return _fetch(Corpus.objects, corpus_id, context, "_corpus_instance_cache")


def creation_paths(user, corpus_pk):
    """Annotation creation requires independent document READ and corpus READ + CREATE."""
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document, DocumentPath

    from .standard import authorized, readable

    if not getattr(user, "is_authenticated", False):
        return DocumentPath.objects.none()
    return active_paths(corpus_pk).filter(
        document__in=Document.objects.filter(readable(Document, user)),
        corpus__in=Corpus.objects.filter(
            readable(Corpus, user), authorized(Corpus, user, P.CREATE)
        ),
    )


def can_use_label(user, corpus, label_pk):
    """Allow a readable label or one supplied by the authorized corpus."""
    from opencontractserver.annotations.models import AnnotationLabel

    from .standard import readable

    allowed = readable(AnnotationLabel, user)
    if corpus.label_set_id is not None:
        allowed |= Q(included_in_labelset=corpus.label_set_id)
    try:
        return AnnotationLabel.objects.filter(allowed, pk=label_pk).exists()
    except (TypeError, ValueError, OverflowError):
        return False


def label_reaches_beyond(user, label, action):
    """Whether ``action`` on a label also acts on something the user may not touch.

    That is a label set they cannot update, or a row that carries the label. A
    new name or color takes UPDATE on the row's corpus. Deleting a label deletes
    the row, so it takes the same rights as deleting that row.
    """
    from opencontractserver.annotations.models import (
        Annotation,
        LabelSet,
        Relationship,
    )
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document, DocumentRelationship

    from .sources import source_visible
    from .standard import authorized

    editable = LabelSet.objects.filter(authorized(LabelSet, user, P.UPDATE))
    if label.included_in_labelsets.exclude(pk__in=editable.values("pk")).exists():
        return True
    documents = Document.objects.filter(authorized(Document, user, action))
    corpuses = Corpus.objects.filter(authorized(Corpus, user, action))
    in_corpus = Q(corpus__in=corpuses.without_tree_fields())
    in_scope = in_corpus | Q(corpus__isnull=True)
    own = in_scope & Q(structural=False, document__in=documents)
    own &= source_visible(user, action)
    own_links = in_scope & Q(source_document__in=documents)
    own_links &= Q(target_document__in=documents)
    if action == P.UPDATE:
        own |= in_corpus
        own_links |= in_corpus
    return any(
        model.objects.filter(**{field: label}).exclude(allowed).exists()
        for model, field, allowed in (
            (Annotation, "annotation_label", own),
            (Relationship, "relationship_label", own),
            (DocumentRelationship, "annotation_label", own_links),
        )
    )


def valid_endpoints(user, document, corpus, ids):
    """A relationship may link visible annotations in its own document scope."""
    from opencontractserver.annotations.models import Annotation

    if document is None or corpus is None:
        return False
    scope = Q(document=document, corpus=corpus)
    if document.structural_annotation_set_id is not None:
        scope |= Q(
            Q(corpus=corpus) | Q(corpus__isnull=True),
            document__isnull=True,
            structural=True,
            structural_set_id=document.structural_annotation_set_id,
        )
    ids = set(ids)
    visible = Annotation.objects.visible_to_user(user).filter(scope, pk__in=ids)
    return visible.count() == len(ids)


def creation_parents(
    user,
    corpus_pk: int | str,
    document_pk: int | str,
    *,
    request=None,
):
    """Load both authorized parents in one query, without document fan-outs."""
    try:
        path = (
            creation_paths(user, corpus_pk)
            .filter(document_id=document_pk)
            .select_related("document", "corpus")
            .first()
        )
    except (ValueError, TypeError, OverflowError):
        return None
    return (path.document, path.corpus) if path is not None else None


def parent_rights(
    user, document_id, corpus_id=None, context=None, *, include_group_permissions=True
):
    """Membership can supply READ only. It never satisfies a write prerequisite."""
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
        if (
            corpus
            and can(corpus, P.READ)
            and not ethical_walls.walled(user, document, P.READ, request=context)
            and active_paths(corpus.pk).filter(document_id=document.pk).exists()
        ):
            return Rights(read=True)
        return Rights()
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
    cache = getattr(context, "_effective_perms_cache", None)
    if cache is None:
        cache = context._effective_perms_cache = {}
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


def project_rights(user, read, create, update, delete, comment):
    """Legacy GraphQL flags on document-scoped annotation and relationship rows."""

    from .sources import source_visible

    def write_flag(action, parents_allow):
        # The same row can be readable but locked by its analysis or extract.
        # Compute the flags with subqueries, without issuing a check per row.
        allowed = source_visible(user, action) if parents_allow else Value(False)
        return Case(
            When(
                structural=True, then=Value(bool(getattr(user, "is_superuser", False)))
            ),
            default=allowed,
            output_field=BooleanField(),
        )

    return dict(
        _can_read=Value(read),
        _can_create=Value(create),
        _can_update=write_flag(P.UPDATE, update),
        _can_delete=write_flag(P.DELETE, delete),
        _can_comment=Value(comment),
    )


def row_rights(row, user, context):
    """Effective grants for authorized rows returned without a queryset projection.

    This includes mutation payloads. Walls grants on an annotation do not
    confer write permission on its parents.
    """
    if row.document_id is None:
        # Shared structure was authorized through a scoped document listing.
        if not row.structural:
            return Rights()
        admin = bool(getattr(user, "is_superuser", False))
        return Rights(read=True, update=admin, delete=admin)
    parents = parent_rights(user, row.document_id, row.corpus_id, context)
    if row.structural:
        admin = bool(getattr(user, "is_superuser", False))
        return parents._replace(update=admin, delete=admin)
    if row.created_by_analysis_id or row.created_by_extract_id:
        return parents._replace(
            update=parents.update and row.user_can(user, P.UPDATE, request=context),
            delete=parents.delete and row.user_can(user, P.DELETE, request=context),
        )
    return parents


def can_access_row(
    manager,
    user,
    row,
    action,
    *,
    relationship=False,
    include_group_permissions=True,
    request=None,
):
    """Authors remain subject to parent permissions, including after revocation."""
    from opencontractserver.shared.user_can_mixin import resolve_user_for_user_can

    user = resolve_user_for_user_can(user)
    if user is None:
        return False

    def listed():
        return (
            action == P.READ
            and manager.visible_to_user(user).filter(pk=row.pk).exists()
        )

    if not getattr(user, "is_authenticated", False):
        return listed()
    structural = getattr(row, "structural", False)
    if structural and action != P.READ:
        return bool(user.is_superuser)
    owner = getattr(row, "creator_id", None) == user.pk and action not in (
        P.PUBLISH,
        P.PERMISSION,
    )

    if not owner and not structural:
        for field in ("created_by_analysis", "created_by_extract"):
            if getattr(row, field + "_id", None) is None:
                continue
            source = getattr(row, field)
            if source is None or not source.user_can(
                user,
                action,
                include_group_permissions=include_group_permissions,
                request=request,
            ):
                return False
    if getattr(row, "document_id", None) is None:
        return not relationship and listed()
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

    direct = Q(document_id=document.pk)
    if corpus_id is None:
        from opencontractserver.corpuses.models import Corpus

        from .standard import readable_rows

        scope = Q(corpus__isnull=True) | Q(corpus__in=readable_rows(Corpus, user))
        direct &= Q(structural=True) & scope
    else:
        scope = Q(corpus__isnull=True) | Q(corpus_id=corpus_id)
        direct &= Q(corpus_id=corpus_id)
    if document.structural_annotation_set_id:
        direct |= Q(
            scope,
            document__isnull=True,
            structural=True,
            structural_set_id=document.structural_annotation_set_id,
        )
    if ethical_walls.walled(user, document, P.READ):
        return model.objects.none()
    rows = model.objects.filter(direct, source_visible(user))
    if structural is not None:
        rows = rows.filter(structural=structural)
    if not analysis_id:
        return rows.filter(analysis__isnull=True)
    return rows.filter(analysis__in=visible_analyses_for(user).filter(pk=analysis_id))


def corpus_rows(model, user, corpus_id):
    """Direct rows belong to this corpus. Shared structure needs a live member."""
    from opencontractserver.documents.models import Document

    from .corpuses import documents_in_corpus
    from .sources import source_visible

    documents = documents_in_corpus(Document.objects.all(), user, corpus_id)
    qs = model.objects.filter(
        Q(corpus_id=corpus_id, document_id__in=documents)
        | Q(
            Q(corpus_id=corpus_id) | Q(corpus__isnull=True),
            structural=True,
            document__isnull=True,
            structural_set_id__in=documents.values("structural_annotation_set_id"),
        )
    )

    return qs.filter(source_visible(user))


def attached_corpus_annotations(user, corpus_id):
    """Document badges/counts include legacy standalone rows only with direct READ."""
    from opencontractserver.annotations.models import Annotation
    from opencontractserver.documents.models import Document

    from .sources import source_visible
    from .standard import readable

    rows = Annotation.objects.filter(
        Q(corpus_id=corpus_id)
        | Q(
            corpus__isnull=True,
            document__in=Document.objects.filter(readable(Document, user)),
        ),
        source_visible(user),
        document__path_records__corpus_id=corpus_id,
        document__path_records__is_current=True,
        document__path_records__is_deleted=False,
    )
    return ethical_walls.scoped_rows(rows, user, document="document")


def browse_annotations(rows, user):
    """Global browse uses correlated EXISTS to keep one result per row without DISTINCT."""
    from django.db.models import Exists, OuterRef

    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document

    from .corpuses import member_of_row_corpus, without_deleted_documents
    from .sources import source_visible
    from .standard import readable, readable_rows

    documents = Document.objects.filter(readable(Document, user))
    direct = Q(Exists(documents.filter(pk=OuterRef("document_id"))))
    shared_structure = Q(document__isnull=True, structural=True) & Exists(
        documents.filter(structural_annotation_set_id=OuterRef("structural_set_id"))
    )
    corpus = Q(corpus__isnull=True) | Exists(
        readable_rows(Corpus, user).filter(pk=OuterRef("corpus_id"))
    )
    allowed = without_deleted_documents(rows).filter(corpus)
    if not getattr(user, "is_authenticated", False):
        return allowed.filter(direct | shared_structure, structural=True)
    return ethical_walls.scoped_rows(
        allowed.filter(
            direct | shared_structure | member_of_row_corpus(), source_visible(user)
        ),
        user,
        document="document",
    )


def browse_relationships(rows, user):
    from .corpuses import without_deleted_documents
    from .sources import source_visible

    return without_deleted_documents(rows).filter(
        readable_parents(user), source_visible(user)
    )


def readable_feedback(model, user):
    """Keep the annotation lookup correlated. Global feedback browse excludes group-only grants."""
    from django.db.models import Exists, OuterRef

    from opencontractserver.annotations.models import Annotation

    from .standard import readable

    annotation = Annotation.objects.visible_to_user(user).filter(
        pk=OuterRef("commented_annotation_id")
    )
    return readable(model, user, include_groups=False) | Exists(annotation)


def readable_parents(user, *, include_groups=True):
    """A relationship requires current access to both parents."""
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document

    from .corpuses import member_of_row_corpus
    from .standard import readable_rows

    def visible(model):
        return readable_rows(model, user, include_groups=include_groups)

    parents = (Q(document__in=visible(Document)) | member_of_row_corpus()) & (
        Q(corpus__isnull=True) | Q(corpus__in=visible(Corpus))
    )
    # Membership of a readable corpus must not reach past a walled document.
    return ethical_walls.scoped(parents, user, document="document")


def readable_notes(user, *, include_groups=True):
    allowed = readable_parents(user, include_groups=include_groups)
    if getattr(user, "is_authenticated", False):
        # Authors keep their own notes, but not inside a walled-off matter.
        allowed |= ethical_walls.scoped(
            Q(creator=user), user, corpus="corpus", document="document"
        )
    else:
        allowed &= Q(is_public=True)
    return allowed


def can_access_note(
    user, note, action, *, include_group_permissions=True, request=None
):
    from opencontractserver.shared.user_can_mixin import resolve_user_for_user_can

    from .roles import is_creator

    user = resolve_user_for_user_can(user)
    if user is None:
        return False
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
    if is_creator(user, note):
        return not ethical_walls.scope_walled(
            user, note.corpus, note.document, request=request
        )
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

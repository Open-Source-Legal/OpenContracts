"""Rights inherited by annotations, relationships and document metadata."""

from typing import Any, NamedTuple

from django.db import transaction
from django.db.models import BooleanField, Case, Q, Value, When

from opencontractserver.shared.grant_cache import GrantSnapshot, grant_revision
from opencontractserver.types.enums import PermissionTypes as P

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


def creation_parents(
    user,
    corpus_pk: int | str,
    document_pk: int | str,
    *,
    request=None,
):
    """New annotations need independent document READ, corpus READ and CREATE, and a live path."""
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document
    from opencontractserver.shared.services import BaseService

    if not getattr(user, "is_authenticated", False):
        return None
    document = BaseService.get_or_none(Document, document_pk, user, request=request)
    corpus = BaseService.get_or_none(Corpus, corpus_pk, user, request=request)
    if document is None or corpus is None:
        return None

    if BaseService.require_permission(corpus, user, P.CREATE, request=request):
        return None

    if not active_paths(corpus.pk).filter(document_id=document.pk).exists():
        return None

    return document, corpus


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
    """A relationship author bypasses parents. An annotation author bypasses only the source."""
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
    if owner and relationship:
        return True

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
        direct &= Q(structural=True)
    else:
        direct &= Q(corpus_id=corpus_id)
    if document.structural_annotation_set_id:
        direct |= Q(
            structural=True, structural_set_id=document.structural_annotation_set_id
        )
    rows = model.objects.filter(direct, source_visible(user))
    if structural is not None:
        rows = rows.filter(structural=structural)
    if not analysis_id:
        return rows.filter(analysis__isnull=True)
    return rows.filter(analysis__in=visible_analyses_for(user).filter(pk=analysis_id))


def browse_annotations(rows, user):
    """Global browse uses correlated EXISTS to keep one result per row without DISTINCT."""
    from django.db.models import Exists, OuterRef

    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document

    from .corpuses import member_of_row_corpus, without_deleted_documents
    from .sources import source_visible
    from .standard import readable

    documents = Document.objects.filter(readable(Document, user))
    direct = Q(Exists(documents.filter(pk=OuterRef("document_id"))))
    shared_structure = Q(document__isnull=True, structural=True) & Exists(
        documents.filter(structural_annotation_set_id=OuterRef("structural_set_id"))
    )
    corpus = Q(corpus__isnull=True) | Exists(
        Corpus.objects.filter(readable(Corpus, user), pk=OuterRef("corpus_id"))
    )
    allowed = without_deleted_documents(rows).filter(corpus)
    if not getattr(user, "is_authenticated", False):
        return allowed.filter(direct | shared_structure, structural=True)
    return allowed.filter(
        direct | shared_structure | member_of_row_corpus(), source_visible(user)
    )


def browse_relationships(rows, user):
    from .corpuses import without_deleted_documents
    from .sources import source_visible

    return without_deleted_documents(rows).filter(
        owned_or_readable_parents(user), source_visible(user)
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


def owned_or_readable_parents(user, *, include_groups=True):
    """Notes and relationships allow their author or a reader of both parents."""
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document

    from .corpuses import member_of_row_corpus
    from .standard import readable

    def visible(model):
        return model.objects.filter(
            readable(model, user, include_groups=include_groups)
        )

    allowed = (Q(document__in=visible(Document)) | member_of_row_corpus()) & (
        Q(corpus__isnull=True) | Q(corpus__in=visible(Corpus))
    )
    if getattr(user, "is_authenticated", False):
        allowed |= Q(creator=user)
    return allowed


def readable_notes(user, *, include_groups=True):
    allowed = owned_or_readable_parents(user, include_groups=include_groups)
    if not getattr(user, "is_authenticated", False):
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
        return True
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

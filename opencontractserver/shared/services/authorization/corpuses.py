"""Access to current corpus contents and the boundary for publication."""

from django.core.exceptions import ValidationError

from opencontractserver.types.enums import PermissionTypes

PUBLICATION_BLOCKED = (
    "Cannot publish this corpus. Remove or copy documents shared with another "
    "owner's private corpus before publishing."
)


def active_paths(corpus_id):
    from opencontractserver.documents.models import DocumentPath

    return DocumentPath.objects.filter(
        corpus_id=corpus_id, is_current=True, is_deleted=False
    )


def readable_paths(user, corpus_id, *, history=False):
    """Current live paths need corpus READ. History also needs document READ."""
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document, DocumentPath

    from .standard import readable

    paths = DocumentPath.objects.filter(
        corpus_id=corpus_id, corpus__in=Corpus.objects.filter(readable(Corpus, user))
    )
    if history:
        return paths.filter(
            document__in=Document.objects.filter(readable(Document, user))
        )
    return paths.filter(is_current=True, is_deleted=False)


def check_publication(corpus, *, lock=False):
    """Preflight before enqueue, then repeat under locks at the public transition."""
    from opencontractserver.documents.models import Document, DocumentPath

    ids = active_paths(corpus.pk).values("document_id")
    if lock:
        # The caller holds the corpus row. Lock shared records in a stable order
        # before examining other memberships or changing any document flag.
        ids = list(
            Document.objects.select_for_update()
            .filter(pk__in=ids)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
    if (
        DocumentPath.objects.filter(
            document_id__in=ids,
            corpus__is_public=False,
            is_current=True,
            is_deleted=False,
        )
        .exclude(corpus_id=corpus.pk)
        .exclude(corpus__creator_id=corpus.creator_id)
        .exists()
    ):
        raise ValidationError(PUBLICATION_BLOCKED, code="shared_private_document")
    return ids


def member_of_row_corpus(document_field="document_id"):
    """Use only alongside a READ check on this row's own corpus."""
    from django.db.models import Exists, OuterRef, Q

    paths = active_paths(OuterRef("corpus_id"))
    return Q(Exists(paths.filter(document_id=OuterRef(document_field))))


def without_deleted_documents(rows):
    """Hide orphaned rows after trash or supersession. Keep standalone and never-linked rows."""
    from django.db.models import Exists, OuterRef

    from opencontractserver.documents.models import DocumentPath

    paths = DocumentPath.objects.filter(
        document_id=OuterRef("document_id"), corpus_id=OuterRef("corpus_id")
    )
    return rows.exclude(Exists(paths) & ~member_of_row_corpus())


def documents_in_corpus(rows, user, corpus_id, *, include_history=False):
    """Corpus READ covers live paths only. History still needs independent READ."""
    from django.db.models import Q

    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import DocumentPath

    from .standard import readable

    paths = DocumentPath.objects.filter(
        corpus_id=corpus_id,
        is_deleted=False,
        corpus__in=Corpus.objects.filter(readable(Corpus, user)),
    )
    allowed = Q(is_current=True)
    if include_history:
        direct = rows.model.objects.filter(readable(rows.model, user))
        allowed |= Q(document__in=direct)
    return rows.filter(pk__in=paths.filter(allowed).values("document_id"))


def can_read_contents(user, corpus, *, request=None):
    """List or view folders, files and their history."""
    return corpus.user_can(user, PermissionTypes.READ, request=request)


def can_change_contents(user, corpus, *, request=None):
    """Add, move, rename or restore a folder or file."""
    return corpus.user_can(user, PermissionTypes.UPDATE, request=request)


def can_extend_labels(user, corpus, *, request=None):
    """Attaching a new set edits the corpus. Adding to a shared set edits the set."""
    label_set = corpus.label_set
    target = label_set if label_set is not None else corpus
    return target.user_can(
        user, PermissionTypes.READ, request=request
    ) and target.user_can(user, PermissionTypes.UPDATE, request=request)


def can_ensure_label(user, corpus, text, kind, *, request=None):
    """Existing corpus vocabulary can be used without editing the label set."""
    if (
        corpus.label_set_id
        and corpus.label_set.annotation_labels.filter(
            text=text, label_type=kind
        ).exists()
    ):
        return True
    return can_extend_labels(user, corpus, request=request)


def can_delete_contents(user, corpus, *, request=None):
    """Delete folders or files, including permanent deletion and emptying trash."""
    return corpus.user_can(user, PermissionTypes.DELETE, request=request)


def can_view_moderators(user, corpus):
    """Assignment grants access to the directory, even with no action powers."""
    return bool(
        getattr(user, "is_authenticated", False)
        and (
            user.is_superuser
            or corpus.creator_id == user.pk
            or corpus.moderators.filter(user=user).exists()
        )
    )

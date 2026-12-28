"""Access to current corpus contents and the boundary for publication."""

from django.core.exceptions import ValidationError

from opencontractserver.shared.QuerySets import is_live
from opencontractserver.types.enums import LabelType, PermissionTypes

from . import _MALFORMED_KEY, ethical_walls, log_attempt, log_denial, one_of
from .roles import site_admin

PUBLICATION_BLOCKED = (
    "Cannot publish this corpus. Remove or copy documents shared with another "
    "owner's private corpus before publishing."
)


def active_paths(corpus_id):
    """``corpus_id`` is one ID or a set of them."""
    from opencontractserver.documents.models import DocumentPath

    lookup = "corpus_id__in" if isinstance(corpus_id, set) else "corpus_id"
    return DocumentPath.objects.live(**{lookup: corpus_id})


def covered_paths(user, corpus_id):
    """Live paths to the documents that READ on this corpus opens to ``user``.

    Corpus READ stands in for READ on the document itself, so the wall around a
    single document is applied here. Check READ on the corpus separately.
    """
    return active_paths(corpus_id).filter(
        ethical_walls.scope_fence(user, document="document")
    )


def reachable_paths(user):
    """Live paths to the documents that any corpus opens to ``user``."""
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import DocumentPath

    from .standard import readable_rows

    return DocumentPath.objects.live(
        ethical_walls.scope_fence(user, document="document"),
        corpus__in=readable_rows(Corpus, user),
    )


def readable_paths(user, corpus_id, *, history=False):
    """Current live paths need corpus READ. History also needs document READ."""
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document, DocumentPath

    from .standard import readable_rows

    paths = (
        DocumentPath.objects.filter(
            corpus_id=corpus_id,
            document__in=readable_rows(Document, user),
        )
        if history
        else covered_paths(user, corpus_id)
    )
    return paths.filter(corpus__in=readable_rows(Corpus, user))


def filed_documents(rows, user):
    """Paths of any corpus. Like ``readable_paths``, the past takes document READ."""
    from django.db.models import Q

    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document

    from .standard import readable_rows

    covered = is_live() & ethical_walls.scope_fence(user, document="document")
    return rows.filter(
        covered | Q(document__in=readable_rows(Document, user)),
        corpus__in=readable_rows(Corpus, user),
    )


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
        DocumentPath.objects.live(document_id__in=ids, corpus__is_public=False)
        .exclude(corpus_id=corpus.pk)
        .exclude(corpus__creator_id=corpus.creator_id)
        .exists()
    ):
        raise ValidationError(PUBLICATION_BLOCKED, code="shared_private_document")
    return ids


def member_of_row_corpus(document_field="document_id"):
    """The document is live in this row's corpus. Says nothing about access."""
    from django.db.models import Exists, OuterRef, Q

    paths = active_paths(OuterRef("corpus_id"))
    return Q(Exists(paths.filter(document_id=OuterRef(document_field))))


def covered_by_row_corpus(user, document_field="document_id"):
    """Use only alongside a READ check on this row's own corpus."""
    from django.db.models import Exists, OuterRef, Q

    paths = covered_paths(user, OuterRef("corpus_id"))
    return Q(Exists(paths.filter(document_id=OuterRef(document_field))))


def shown_in(corpus_id):
    """Rows of this corpus, and parser output that belongs to none.

    Use only alongside a condition that the document is in the corpus. Parser output
    goes with its document, on the set that its copies share or, before there were
    sets, on the document.
    """
    from django.db.models import Q

    return Q(corpus_id=corpus_id) | Q(corpus__isnull=True, structural=True)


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

    from .standard import readable, readable_rows

    paths = DocumentPath.objects.filter(
        corpus_id=corpus_id,
        is_deleted=False,
        corpus__in=readable_rows(Corpus, user),
    )
    allowed = Q(is_current=True)
    if include_history:
        direct = rows.model.objects.filter(readable(rows.model, user))
        allowed |= Q(document__in=direct)
    # Corpus READ stands in for document READ, but not past the document's wall.
    return rows.filter(
        ethical_walls.fence(rows.model, user),
        pk__in=paths.filter(allowed).values("document_id"),
    )


def _allowed(user, row, action, request, attempt=True):
    """A check that leaves a record of a refusal, as lookups do.

    ``attempt=False`` only asks, for instance to show or hide a button.
    """
    allowed = row.user_can(user, action, request=request)
    if attempt and not allowed:
        log_denial(user, row, action)
    return allowed


def can_read_contents(user, corpus, *, request=None):
    """List or view folders, files and their history."""
    return _allowed(user, corpus, PermissionTypes.READ, request)


def can_change_contents(user, corpus, *, request=None):
    """Add, move, rename or restore a folder or file."""
    return _allowed(user, corpus, PermissionTypes.UPDATE, request)


def document_record_error(user, corpus_id, document_id, action, *, request=None):
    """Why ``user`` may not write what a corpus keeps about a document, or ``""``.

    That is its metadata values and its summary. They belong to the corpus, so
    writing takes ``action`` there, and READ on the document itself. Owning the
    document or having written the last value gives no right of its own. A legal
    hold on the document covers them.
    """
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document

    if not user.is_authenticated:
        return "Authentication required"
    readable = Document.objects.visible_to_user(user)
    try:
        contents = documents_in_corpus(readable, user, corpus_id)
        filed = Document.objects.filter(
            pk__in=active_paths(corpus_id).values("document_id")
        )
        found = contents.filter(pk=document_id).exists()
        if not found:
            log_attempt(user, Document, document_id, action, among=filed)
    except _MALFORMED_KEY:
        found = False
    if not found:
        return "Document not found or not accessible"
    kept = ethical_walls.walled_rows(Document, user, action)
    if kept.filter(pk=document_id).exists():
        log_attempt(user, Document, document_id, action)
        return f"You don't have {action.value} permission on this document"
    corpus = Corpus.objects.get(pk=corpus_id)
    if not _allowed(user, corpus, action, request):
        return f"You don't have {action.value} permission on this corpus"
    return ""


def can_replace_document(user, path, *, request=None, attempt=True):
    """Put a new version at ``path``: by upload, or by restoring an earlier one.

    Changing the corpus is checked separately, by ``can_change_contents``. The
    document at the path must be the user's to change as well, or theirs from the
    first version: a version from an earlier release belongs to its uploader.
    An ethical wall stops both.
    """
    document, update = path.document, PermissionTypes.UPDATE
    if (
        user.is_authenticated
        and version_tree_owner_id(document) == user.pk
        and not ethical_walls.walled(user, document, update, request=request)
    ):
        return True
    return _allowed(user, document, update, request, attempt)


def version_tree_owner_id(document):
    """The creator of the first version, whom new versions of it belong to."""
    from opencontractserver.documents.models import Document

    return (
        Document.objects.filter(version_tree_id=document.version_tree_id)
        .order_by("pk")
        .values_list("creator_id", flat=True)
        .first()
    )


def has_labels_of_its_own(corpus):
    """Whether a new label changes this corpus alone.

    A corpus without a set, or with the default one, gets a set of its own for new
    labels (``Corpus.ensure_labels_and_labelset``).
    """
    label_set = corpus.label_set
    if label_set is None or label_set.is_default:
        return True
    others = label_set.used_by_corpuses.exclude(pk=corpus.pk)
    return label_set.corpus_id == corpus.pk and not others.exists()


def can_extend_labels(user, corpus, *, request=None, attempt=True):
    """Adding to the label set edits the set. A corpus that has yet to get one is edited."""
    label_set = corpus.label_set
    target = corpus if label_set is None or label_set.is_default else label_set
    return _allowed(user, target, PermissionTypes.UPDATE, request, attempt)


def find_labels(corpus, wanted):
    """The labels of the set of ``corpus`` among ``wanted``, by type and text.

    The oldest of duplicates wins, as in ``Corpus.ensure_labels_and_labelset``.
    """
    if corpus.label_set is None or not wanted:
        return {}
    rows = corpus.label_set.annotation_labels.filter(
        label_type__in={kind for kind, _ in wanted},
        text__in={text for _, text in wanted},
    )
    found = {(label.label_type, label.text): label for label in rows.order_by("-pk")}
    return {pair: label for pair, label in found.items() if pair in wanted}


def unavailable_labels(user_val, corpus, wanted, *, request=None):
    """Which of ``wanted`` this user may not put on anything in ``corpus``.

    Existing vocabulary can be used without editing the label set. Not so a label
    behind an ethical wall. The set has it already, so it is not added again either.
    """
    from opencontractserver.annotations.models import AnnotationLabel
    from opencontractserver.shared.user_can_mixin import resolve_user_for_user_can

    user = resolve_user_for_user_can(user_val)
    known = find_labels(corpus, wanted)
    missing = wanted - set(known)
    if missing and can_extend_labels(user, corpus, request=request):
        missing = set()
    if known and ethical_walls.walled(
        user, corpus.label_set, PermissionTypes.READ, request=request
    ):
        return missing | set(known)
    walled = ethical_walls.walled_rows(AnnotationLabel, user).filter(
        pk__in=[label.pk for label in known.values()]
    )
    hidden = set(walled.values_list("pk", flat=True))
    return missing | {pair for pair, label in known.items() if label.pk in hidden}


def can_ensure_label(user, corpus, text, kind, *, request=None):
    """``unavailable_labels`` for one label. ``kind`` is its type."""
    wanted = {(LabelType(kind).value, text)}
    return not unavailable_labels(user, corpus, wanted, request=request)


def import_destinations(user, *, annotated=False):
    """A document upload edits the corpus. Importing annotations also needs CREATE."""
    from opencontractserver.corpuses.models import Corpus

    from .standard import authorized

    if not user.is_authenticated or not user.is_active:
        return Corpus.objects.none()
    rows = Corpus.objects.filter(authorized(Corpus, user, PermissionTypes.UPDATE))
    if annotated:
        rows = rows.filter(authorized(Corpus, user, PermissionTypes.CREATE))
    return rows


def import_destination(user, corpus_id, *, annotated=False):
    """One of them, or ``Corpus.DoesNotExist``."""
    rows = import_destinations(user, annotated=annotated)
    return one_of(rows, corpus_id, user, PermissionTypes.UPDATE, required=True)


def annotated_import_target(user, corpus_id, data):
    """Authorize the document, its annotations and any additions to the label set."""
    from opencontractserver.annotations.models import (
        DOC_TYPE_LABEL,
        TOKEN_LABEL,
    )

    rows = import_destinations(user, annotated=True).select_related("label_set")
    corpus = one_of(rows, corpus_id, user, PermissionTypes.UPDATE)
    if corpus is None or corpus.label_set is None:
        return None

    # Existing vocabulary is available through the corpus. Extending a
    # potentially shared label set needs authority on the set itself.
    wanted = {
        (label.get("label_type") or kind, label.get("text") or name)
        for kind, key in ((TOKEN_LABEL, "text_labels"), (DOC_TYPE_LABEL, "doc_labels"))
        for name, label in data.get(key, {}).items()
    }
    return None if unavailable_labels(user, corpus, wanted) else corpus


def can_delete_contents(user, corpus, *, request=None):
    """Delete folders or files, including permanent deletion and emptying trash."""
    return _allowed(user, corpus, PermissionTypes.DELETE, request)


def can_view_moderators(user, corpus):
    """Assignment grants access to the directory, even with no action powers."""
    return bool(
        getattr(user, "is_authenticated", False)
        and (
            site_admin(user)
            or corpus.creator_id == user.pk
            or corpus.moderators.filter(user=user).exists()
        )
        and not ethical_walls.walled(user, corpus, PermissionTypes.READ)
    )

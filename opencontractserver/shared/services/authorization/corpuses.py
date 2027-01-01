"""Access to current corpus contents and the boundary for publication."""

from django.core.exceptions import ValidationError
from django.db.models import Exists, OuterRef, Q

from opencontractserver.corpuses.models import Corpus, CorpusFolder
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.shared.QuerySets import is_live
from opencontractserver.types.enums import PermissionTypes

from . import (
    MALFORMED_KEY,
    ethical_walls,
    may,
    refused,
    went_without,
)
from .roles import is_creator, site_admin
from .standard import readable, readable_rows

PUBLICATION_BLOCKED = (
    "Cannot publish this corpus. Remove or copy documents shared with another "
    "owner's private corpus before publishing."
)


def active_paths(corpus_id):
    """``corpus_id`` is one ID or a set of them."""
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


def covered_paths_of(user, document):
    """The same for one document, in any corpus."""
    return DocumentPath.objects.live(
        ethical_walls.scope_fence(user, document="document"), document=document
    )


def documents_open_in(user, corpus_id):
    """What somebody who can read this corpus may open: its live documents, and those that
    they can read by themselves. Check READ on the corpus separately."""
    covered = covered_paths(user, corpus_id).values("document_id")
    return Document.objects.filter(Q(pk__in=covered) | readable(Document, user))


def reachable_paths(user):
    """Live paths to the documents that any corpus opens to ``user``."""
    return DocumentPath.objects.live(
        ethical_walls.scope_fence(user, document="document"),
        corpus__in=readable_rows(Corpus, user),
    )


def covered_documents(user, corpus_id=None):
    """The documents that READ on a corpus opens to ``user``: on this one, or on any."""
    paths = reachable_paths(user)
    if corpus_id is not None:
        paths = paths.filter(corpus_id=corpus_id)
    return Document.objects.filter(pk__in=paths.values("document_id"))


def can_open(user, document):
    """READ on the document itself, or on a corpus that has it now."""
    covered = reachable_paths(user).filter(document=document)
    shown = Q(pk__in=covered.values("document_id")) | readable(Document, user)
    return Document.objects.filter(shown, pk=document.pk).exists()


def readable_paths(user, corpus_id, *, history=False):
    """Current live paths need corpus READ. History also needs document READ."""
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
    covered = is_live() & ethical_walls.scope_fence(user, document="document")
    return rows.filter(
        covered | Q(document__in=readable_rows(Document, user)),
        corpus__in=readable_rows(Corpus, user),
    )


def check_publication(corpus, *, lock=False):
    """Preflight before enqueue, then repeat under locks at the public transition."""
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
    paths = active_paths(OuterRef("corpus_id"))
    return Q(Exists(paths.filter(document_id=OuterRef(document_field))))


def covered_by_row_corpus(user, document_field="document_id"):
    """Use only alongside a READ check on this row's own corpus."""
    paths = covered_paths(user, OuterRef("corpus_id"))
    return Q(Exists(paths.filter(document_id=OuterRef(document_field))))


def shown_in(corpus_id):
    """Rows of this corpus, and parser output that belongs to none.

    Use only alongside a condition that the document is in the corpus. Parser output
    goes with its document, on the set that its copies share or, before there were
    sets, on the document.
    """
    return Q(corpus_id=corpus_id) | Q(corpus__isnull=True, structural=True)


def without_deleted_documents(rows):
    """Hide orphaned rows after trash or supersession. Keep standalone and never-linked rows."""
    paths = DocumentPath.objects.filter(
        document_id=OuterRef("document_id"), corpus_id=OuterRef("corpus_id")
    )
    return rows.exclude(Exists(paths) & ~member_of_row_corpus())


def documents_in_corpus(rows, user, corpus_id, *, include_history=False):
    """Corpus READ covers live paths only. History still needs independent READ."""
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


def can_read_memory(user, corpus):
    """The shared memory of a corpus is read with it. A wall can be around the document
    that holds it. Check READ on the corpus separately."""
    return not _memory_is_walled(user, corpus, PermissionTypes.READ)


def can_change_memory(user, corpus):
    """Shared memory changes with the corpus, unless its document has to stay as it is."""
    return corpus.user_can(user, PermissionTypes.CRUD) and not _memory_is_walled(
        user, corpus, PermissionTypes.UPDATE
    )


def _memory_is_walled(user, corpus, action):
    document = corpus.memory_document
    return document is not None and ethical_walls.walled(user, document, action)


def can_read_contents(user, corpus):
    """List or view folders, files and their history."""
    return may(user, corpus, PermissionTypes.READ)


def can_change_contents(user, corpus):
    """Add, move, rename or restore a folder or file."""
    return may(user, corpus, PermissionTypes.UPDATE)


def can_access_folder(user, folder, action):
    """The corpus decides about its folders. A wall can be around a folder alone."""
    if not may(user, folder.corpus, action):
        return False
    if ethical_walls.walled(user, folder, action):
        refused(user, folder, action)
        return False
    return True


def folder_that_has_to_stay(user, folders, action):
    """One of ``folders`` that a wall or a legal hold keeps from going or moving along with
    others, or ``None``. For whoever may do ``action`` to the corpus."""
    if not ethical_walls.applies(user, CorpusFolder, action):
        return None
    pks = list(folders.values_list("pk", flat=True))
    held = ethical_walls.walled_rows(CorpusFolder, user, action).filter(pk__in=pks)
    folder = held.first()
    if folder is not None:
        refused(user, folder, action)
    return folder


def folders_in(user, corpus_id):
    """The folders that ``user`` can read, in a corpus that they can read.

    ``corpus_id`` is one ID or a set of them, as in ``active_paths``.
    """
    lookup = "corpus_id__in" if isinstance(corpus_id, set) else "corpus_id"
    return CorpusFolder.objects.filter(
        ethical_walls.fence(CorpusFolder, user), **{lookup: corpus_id}
    )


def folder_paths(folders):
    """The path of each of ``folders``, by ID, put together from their names.

    ``folders`` are those that somebody can read, as ``(ID, ID of the parent, name)``.
    A path starts below the nearest folder further up that is not one of them. If folders
    are in each other, it starts with one of these.
    """
    names = {pk: (parent_id, name) for pk, parent_id, name in folders}
    paths: dict[int, str] = {}
    for folder in names:
        todo: dict[int, None] = {}  # In this order, each of them once.
        while folder in names and folder not in paths and folder not in todo:
            todo[folder] = None
            folder = names[folder][0]
        path = paths.get(folder, "")
        for pk in reversed(todo):
            name = names[pk][1]
            paths[pk] = path = f"{path}/{name}" if path else name
    return paths


def folder_paths_in(user, corpus_id):
    """``folder_paths`` of all folders that ``user`` can read there, in one query."""
    folders = without_tree_walk(folders_in(user, corpus_id))
    return folder_paths(folders.values_list("pk", "parent_id", "name"))


def document_record_error(user, corpus_id, document_id, action, records=None):
    """Why ``user`` may not write what a corpus keeps about a document, or ``""``.

    That is its metadata values and its summary. They belong to the corpus, so
    writing takes ``action`` there, and READ on the document itself. Owning the
    document or having written the last value gives no right of its own. A legal
    hold on the document covers them. ``records`` are the rows that would change, if
    there are any yet: a hold can name them instead.
    """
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
            refused(user, Document, action, pk=document_id, among=filed)
            went_without(user, Document, [document_id])
            went_without(user, Corpus, [corpus_id])
    except MALFORMED_KEY:
        found = False
    if not found:
        return "Document not found or not accessible"
    kept = (
        ethical_walls.walled_rows(Document, user, action).filter(pk=document_id).first()
    )
    if kept is None and records is not None:
        walled = ethical_walls.walled_rows(records.model, user, action)
        kept = records.filter(pk__in=walled.values("pk")).first()
    if kept is not None:
        refused(user, kept, action)
        return f"You don't have {action.value} permission on this document"
    corpus = Corpus.objects.get(pk=corpus_id)
    if not may(user, corpus, action):
        return f"You don't have {action.value} permission on this corpus"
    return ""


def can_replace_document(user, path, *, attempt=True, whoever_wrote_it=False):
    """Put a new version at ``path``: by upload, or by restoring an earlier one.

    Changing the corpus is checked separately, by ``can_change_contents``. The
    document at the path must be the user's to change as well, or theirs from the
    first version: a version from an earlier release belongs to its uploader.
    ``whoever_wrote_it`` leaves that out, for a caller with a rule of its own.
    An ethical wall stops all of them.
    """
    document, update = path.document, PermissionTypes.UPDATE
    if (
        user.is_authenticated
        and (whoever_wrote_it or version_tree_owner_id(document) == user.pk)
        and not ethical_walls.walled(user, document, update)
    ):
        return True
    return may(user, document, update, attempt)


def version_tree_owner_id(document):
    """The creator of the first version, whom new versions of it belong to."""
    return (
        Document.objects.filter(version_tree_id=document.version_tree_id)
        .order_by("pk")
        .values_list("creator_id", flat=True)
        .first()
    )


def can_delete_contents(user, corpus):
    """Delete folders or files, including permanent deletion and emptying trash."""
    return may(user, corpus, PermissionTypes.DELETE)


def can_view_moderators(user, corpus):
    """Assignment grants access to the directory, even with no action powers."""
    return bool(
        getattr(user, "is_authenticated", False)
        and (
            site_admin(user)
            or is_creator(user, corpus)
            or corpus.moderators.filter(user=user).exists()
        )
        and not ethical_walls.walled(user, corpus, PermissionTypes.READ)
    )

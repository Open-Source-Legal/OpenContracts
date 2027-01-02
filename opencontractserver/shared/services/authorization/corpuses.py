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
from .standard import by_own_rights, rows_by_own_rights

PUBLICATION_BLOCKED = (
    "Cannot publish this corpus. Remove or copy documents shared with another "
    "owner's private corpus before publishing."
)


ANY = object()  # Another thing than ``None``, which is the ID of no corpus.
ROW_CORPUS = OuterRef("corpus_id")


# Documents in a corpus: five questions. ``corpus_id`` is an ID or a set of them. Without it
# they are about all corpuses.


def active_paths(corpus_id=ANY):
    """What is filed there now. This asks nobody's rights."""
    return _of(DocumentPath.objects.live(), corpus_id)


def covered_paths(user, corpus_id=ANY):
    """Live paths to the documents that READ on this corpus opens to ``user``.

    Corpus READ stands in for READ on the document itself, so the wall around a
    single document is applied here. Check READ on the corpus separately.
    """
    return active_paths(corpus_id).filter(
        ethical_walls.scope_fence(user, document="document")
    )


def readable_paths(user, corpus_id=ANY, *, own=False, history=False, among=None):
    """``covered_paths`` of corpuses that ``user`` can read.

    ``history`` is about the past as well: where the documents are and were, or that they
    are in the trash. That takes READ on the document itself, for its place today too.
    ``own`` adds this to the covered ones. ``among`` are the paths to choose from.
    """
    shown = is_live() & ethical_walls.scope_fence(user, document="document")
    itself = Q(document__in=rows_by_own_rights(Document, user))
    if history:
        shown = itself
    elif own:
        shown |= itself
    paths = DocumentPath.objects.all() if among is None else among
    return _of(paths, corpus_id).filter(
        shown, corpus__in=rows_by_own_rights(Corpus, user)
    )


def covered_documents(user, corpus_id=ANY, *, own=False):
    """The documents that READ on a corpus opens to ``user``: on this one, or on any.

    With ``own`` also those that they can read by themselves, wherever these are.
    """
    shown = Q(pk__in=readable_paths(user, corpus_id).values("document_id"))
    if own:
        shown |= by_own_rights(Document, user)
    return Document.objects.filter(shown)


def documents_in_corpus(rows, user, corpus_id, *, include_history=False):
    """Those of ``rows`` that ``user`` can read in this corpus, as in ``readable_paths``.
    What is in the trash is not in it."""
    paths = readable_paths(user, corpus_id, own=include_history)
    return rows.filter(pk__in=paths.filter(is_deleted=False).values("document_id"))


def _of(paths, corpus_id):
    if corpus_id is ANY:
        return paths
    lookup = "corpus_id__in" if isinstance(corpus_id, set) else "corpus_id"
    return paths.filter(**{lookup: corpus_id})


def on_one_of(paths, document_field="document_id"):
    """``Q`` for rows whose document is on one of ``paths``.

    Take the paths of ``ROW_CORPUS``, which is the corpus of the row. For ``covered_paths``
    the rule has to ask for READ on that as well.
    """
    return Q(Exists(paths.filter(document_id=OuterRef(document_field))))


def can_open(user, document):
    """READ on the document itself, or on a corpus that has it now."""
    # The paths of this document only. PostgreSQL does not see by itself that the others
    # make no difference.
    here = readable_paths(user, among=DocumentPath.objects.filter(document=document))
    shown = Q(pk__in=here.values("document_id")) | by_own_rights(Document, user)
    return Document.objects.filter(shown, pk=document.pk).exists()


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
    return rows.exclude(Exists(paths) & ~on_one_of(active_paths(ROW_CORPUS)))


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


def can_access_folder(user, folder, action):
    """The corpus decides about its folders, and a refusal names it. A wall can be around
    a folder alone."""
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

    UPDATE on the corpus is asked separately. The document at the path must be the user's
    to change as well, or theirs from the first version: a version from an earlier release
    belongs to its uploader.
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

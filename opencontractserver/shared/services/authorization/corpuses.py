"""Access to current corpus contents and the boundary for publication."""

from django.db.models import Exists, OuterRef, Q

from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.shared.QuerySets import is_live

from . import ethical_walls
from .standard import by_own_rights, rows_by_own_rights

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

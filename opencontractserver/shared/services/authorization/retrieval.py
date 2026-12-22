"""What a search may return. Every retrieval surface starts from this scope.

A search finds what its caller can already list, and nothing else:

* **Inside a corpus**, the corpus view. Corpus READ covers every live document
  of that corpus, so it covers their rows too. A document needs no grant of its
  own here.
* **Outside a corpus**, the cross-corpus listing. A document needs its own
  grant, unless the row belongs to a readable corpus that the document is a
  live member of.

In both cases a row's **source** must be visible: results of a private analysis
or extract stay private (``sources.source_visible``). Nothing depends on who
wrote a row or whether it is flagged public.

A missing object and a forbidden object both produce an empty scope, so a
caller cannot probe for IDs.
"""

from django.db.models import Exists, OuterRef, Q

from . import ethical_walls
from .corpuses import active_paths, documents_in_corpus
from .sources import source_visible
from .standard import readable, readable_rows


def source_documents(user, *, corpus_id=None, document_id=None, history=False):
    """Documents a search may draw from.

    ``history`` also admits what used to be in scope: superseded versions and
    documents since moved to the trash. It exists for callers pinned to an
    exact version, such as an extract, and for recovery, and it always needs
    the document's own grant. No user-facing search sets it.
    """
    from opencontractserver.documents.models import Document, DocumentPath

    documents = Document.objects.all()
    if not history:
        documents = documents.filter(is_current=True)
    if document_id is not None:
        documents = documents.filter(pk=document_id)
    if corpus_id is not None:
        # Corpus READ is the grant. It covers the live members of the corpus.
        return documents_in_corpus(documents, user, corpus_id, include_history=history)
    documents = documents.filter(readable(Document, user))
    if not history:
        # Trash and supersession change paths independently of Document.is_current.
        # A standalone document has no path history at all.
        paths = DocumentPath.objects.filter(document_id=OuterRef("pk"))
        documents = documents.filter(
            ~Exists(paths) | Exists(paths.filter(is_current=True, is_deleted=False))
        )
    return documents


def retrievable(model, user, *, corpus_id=None, document_id=None, history=False):
    """Annotation or Relationship rows a search may rank for ``user``.

    The result has no joins and no DISTINCT, so a vector index can order it
    and stop at the requested number of rows.
    """
    from django.contrib.auth.models import AnonymousUser

    user = AnonymousUser() if user is None else user
    documents = source_documents(
        user, corpus_id=corpus_id, document_id=document_id, history=history
    )
    # Parser output is stored once per file and shared by every copy of it,
    # so it has no document of its own and is reached through a copy.
    on_document = Q(document__in=documents) | Q(
        document__isnull=True,
        structural=True,
        structural_set_id__in=documents.filter(
            structural_annotation_set__isnull=False
        ).values("structural_annotation_set_id"),
    )
    if corpus_id is not None:
        # Older documents keep parser output on the document with no corpus.
        in_corpus = Q(corpus_id=corpus_id) | Q(corpus__isnull=True, structural=True)
        return model.objects.filter(on_document, in_corpus, source_visible(user))

    # A row that belongs to a corpus is covered by that corpus, so its
    # document needs no grant of its own. ``_in_own_corpus`` checks the corpus.
    covered = Q(corpus__isnull=False, document__isnull=False)
    if document_id is not None:
        covered &= Q(document_id=document_id)
    rows = model.objects.filter(
        on_document | covered,
        Q(corpus__isnull=True) | _in_own_corpus(user, documents, history),
        source_visible(user),
    )
    # ``covered`` lets the corpus stand in for the document, so a wall around
    # one document has to be applied explicitly.
    rows = ethical_walls.scoped_rows(rows, user, document="document")
    # The cross-corpus listing shows visitors parser output only.
    if not getattr(user, "is_authenticated", False):
        rows = rows.filter(structural=True)
    return rows


def _in_own_corpus(user, documents, history):
    """A corpus-bound hit needs a supporting copy in that same corpus."""
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import DocumentPath

    paths = active_paths(OuterRef("corpus_id"))
    if history:
        paths = DocumentPath.objects.filter(
            corpus_id=OuterRef("corpus_id"), is_deleted=False
        )
    # A shared row has no document FK. Match the set through the eligible
    # copies so a grant on a copy elsewhere cannot supply this membership.
    direct = Exists(paths.filter(document_id=OuterRef("document_id")))
    shared = Exists(
        paths.filter(
            document__in=documents,
            document__structural_annotation_set_id=OuterRef("structural_set_id"),
        )
    )
    return Q(corpus__in=readable_rows(Corpus, user)) & (
        direct | (Q(document__isnull=True) & shared)
    )

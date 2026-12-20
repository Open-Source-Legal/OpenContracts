"""What a search may return. Every retrieval surface starts from this scope.

A search result hands verbatim text to a person or to a model, so retrieval
uses the strictest reading rule in this package. A row is retrievable when
all of the following hold:

1. **Its document** is one the caller can READ in its own right. Membership in
   a readable corpus is not enough here, although it is enough to list the
   same row in a corpus view.
2. **Its corpus**, when it has one, is readable, and the document is a live
   member of it: not in the trash and not a superseded version.
3. **Its source** is visible. Results of a private analysis or extract stay
   private (``sources.source_visible``).
4. **Its author or its publication** admits the caller. Parser output
   (structural rows) needs nothing more. A human-made row is searchable by its
   author, and by other people only once it is published.

A missing object and a forbidden object both produce an empty scope, so a
caller cannot probe for IDs.
"""

from django.db.models import Exists, OuterRef, Q

from .corpuses import active_paths, documents_in_corpus
from .sources import source_visible
from .standard import readable, readable_rows


def source_documents(user, *, corpus_id=None, document_id=None, history=False):
    """Documents a search may draw from (rules 1 and 2).

    ``history`` also admits what used to be in scope: superseded versions and
    documents since moved to the trash. It exists for callers pinned to an
    exact version, such as an extract, and for recovery. No user-facing
    search sets it.
    """
    from opencontractserver.documents.models import Document, DocumentPath

    documents = Document.objects.filter(readable(Document, user))
    if not history:
        documents = documents.filter(is_current=True)
    if document_id is not None:
        documents = documents.filter(pk=document_id)
    if corpus_id is not None:
        documents = documents_in_corpus(
            documents, user, corpus_id, include_history=history
        )
    elif not history:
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
    if corpus_id is None:
        in_corpus = Q(corpus__isnull=True) | _in_own_corpus(user, documents, history)
    else:
        in_corpus = Q(corpus_id=corpus_id) | Q(corpus__isnull=True, structural=True)
    return model.objects.filter(
        on_document,
        in_corpus,
        source_visible(user),
        _authored_or_published(
            user, scoped=corpus_id is not None or document_id is not None
        ),
    )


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


def _authored_or_published(user, *, scoped):
    """Rule 4. Published rows reach signed-in callers in cross-corpus search only.

    Inside one corpus or document, a signed-in caller's search stays on parser
    output and their own rows. Callers without an account have no rows of
    their own, so published rows are all they can add.
    """
    allowed = Q(structural=True)
    if not getattr(user, "is_authenticated", False):
        return allowed | Q(is_public=True)
    allowed |= Q(creator=user)
    return allowed if scoped else allowed | Q(is_public=True)

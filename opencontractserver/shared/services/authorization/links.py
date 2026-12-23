"""Links between documents, drawn by hand or found in the text.

A link gives away that both of its ends exist, so it needs access to both.
"""

from django.db.models import Q

from opencontractserver.types.enums import PermissionTypes as P

from .corpuses import covered_by_row_corpus
from .standard import authorized_rows, readable_rows


def document_links(rows, user):
    """A ``DocumentRelationship`` needs READ on its corpus and on both documents."""
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document

    documents = readable_rows(Document, user)
    return rows.filter(
        Q(corpus__isnull=True) | Q(corpus__in=readable_rows(Corpus, user)),
        Q(source_document__in=documents)
        | covered_by_row_corpus(user, "source_document_id"),
        Q(target_document__in=documents)
        | covered_by_row_corpus(user, "target_document_id"),
    )


def document_link_writable(user, action):
    """The links whose documents and corpus all allow ``action`` to ``user``."""
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document

    documents = authorized_rows(Document, user, action)
    corpuses = authorized_rows(Corpus, user, action)
    return Q(source_document__in=documents, target_document__in=documents) & (
        Q(corpus__isnull=True) | Q(corpus__in=corpuses)
    )


def can_access_document_link(user, link, action, **options):
    """The same for one loaded link. Creating it gives its author no right to it."""
    if action == P.READ:
        rows = type(link).objects.filter(pk=link.pk)
        return document_links(rows, user).exists()
    parents = (link.source_document, link.target_document, link.corpus)
    return all(
        parent.user_can(user, action, **options)
        for parent in parents
        if parent is not None
    )


def _readable_ids(user):
    """IDs of the readable corpuses and documents.

    Loaded once, because the citation rules use each list up to four times and a
    queryset would become a subquery at every use.
    """
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document

    return (
        list(readable_rows(Corpus, user).values_list("pk", flat=True)),
        list(readable_rows(Document, user).values_list("pk", flat=True)),
    )


def _citation_source(corpuses, documents):
    """The corpus of a citation and the annotation it was found in.

    A structural annotation has no document, and any annotation may have no
    corpus. NULL is never in a list, so both need a branch of their own.
    """
    from opencontractserver.documents.models import Document

    structure = Document.objects.filter(
        pk__in=documents, structural_annotation_set__isnull=False
    ).values("structural_annotation_set_id")
    shared = Q(source_annotation__document__isnull=True) & (
        Q(source_annotation__structural_set__isnull=True)
        | Q(source_annotation__structural_set__in=structure)
    )
    return (
        Q(corpus__in=corpuses)
        & (shared | Q(source_annotation__document__in=documents))
        & _missing_or_in("source_annotation__corpus", corpuses)
    )


def _citation_target(corpuses, documents):
    """What a citation points at. A public document in a private corpus stays hidden."""
    return (
        _missing_or_in("target_document", documents)
        & _missing_or_in("target_corpus", corpuses)
        & _missing_or_in("target_annotation__document", documents)
        & _missing_or_in("target_annotation__corpus", corpuses)
    )


def _missing_or_in(field, ids):
    return Q(**{f"{field}__isnull": True}) | Q(**{f"{field}__in": ids})


def citations(rows, user):
    """A ``CorpusReference`` needs READ on both documents themselves.

    Membership in a readable corpus is not enough here, on purpose. It is the
    one place inside a corpus that asks for more.
    """
    readable = _readable_ids(user)
    return rows.filter(_citation_source(*readable), _citation_target(*readable))


def citations_by_source(rows, user):
    """Only the source is checked. The caller must hide targets the user cannot read."""
    return rows.filter(_citation_source(*_readable_ids(user)))

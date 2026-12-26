"""Links between documents, drawn by hand or found in the text.

A link gives away that both of its ends exist, so it needs access to both.
"""

from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import Coalesce

from opencontractserver.types.enums import PermissionTypes as P

from .corpuses import covered_by_row_corpus, filed_documents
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


def _readable_rows(user):
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document

    return readable_rows(Corpus, user), readable_rows(Document, user)


def _readable(field, rows):
    """The row that ``field`` points at is one of ``rows``.

    Asked for each citation (``EXISTS``), because nearly every query is about the
    citations of one corpus or document. A set of everything readable, whether as ids
    or as ``IN``, costs more the larger the library is. The figures are in
    ``docs/test_scripts/citation_access_query_cost.md``.
    """
    return Q(Exists(rows.filter(pk=OuterRef(f"{field}_id"))))


def _missing_or_readable(field, rows):
    return Q(**{f"{field}__isnull": True}) | _readable(field, rows)


def _source_is_readable(corpuses, documents):
    """A structural annotation belongs to a set of them instead of a document. It
    takes READ on one document that uses the set."""
    structure = documents.filter(
        structural_annotation_set=OuterRef("source_annotation__structural_set_id")
    )
    return (
        _readable("corpus", corpuses),
        _missing_or_readable("source_annotation__corpus", corpuses),
        _readable("source_annotation__document", documents) | Q(Exists(structure)),
    )


def citations_by_source(rows, user):
    """Only the source is checked. The caller must hide targets the user cannot read."""
    return rows.filter(*_source_is_readable(*_readable_rows(user)))


def citations(rows, user):
    """A ``CorpusReference`` needs READ on both documents themselves.

    Membership in a readable corpus is not enough here, on purpose. It is the
    one place inside a corpus that asks for more. A public document in a private
    corpus stays hidden.
    """
    corpuses, documents = _readable_rows(user)
    return rows.filter(
        *_source_is_readable(corpuses, documents),
        _missing_or_readable("target_document", documents),
        _missing_or_readable("target_corpus", corpuses),
        _missing_or_readable("target_annotation__document", documents),
        _missing_or_readable("target_annotation__corpus", corpuses),
    )


def citations_of_hidden_targets(rows, user):
    """The citations whose target ``user`` cannot open. Its address must stay hidden.

    That includes a citation without a target: the address is of one that is gone.
    A target opens in the corpus that holds it, which is the citing one if no other is set.
    The address names the cited version, so READ on a newer one is not enough.
    """
    from opencontractserver.documents.models import DocumentPath

    filed = DocumentPath.objects.filter(
        corpus_id=OuterRef("_home"),
        document_id=OuterRef("target_document_id"),
        is_deleted=False,
    )
    return rows.annotate(_home=Coalesce("target_corpus_id", "corpus_id")).exclude(
        Exists(filed_documents(filed, user))
    )

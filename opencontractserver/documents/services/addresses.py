"""Documents by the slugs in their URL."""

from collections.abc import Iterable
from typing import Any, Optional

from django.db.models import Exists, OuterRef, Q, QuerySet

from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization import opened
from opencontractserver.shared.services.authorization.corpuses import (
    covered_paths,
    filed_documents,
    readable_paths,
)


class DocumentAddressService(BaseService):
    """What ``/d/{owner}/{document}`` and ``/d/{owner}/{corpus}/{document}`` open."""

    @classmethod
    def resolve(
        cls,
        user: Any,
        owner_slug: str,
        document_slug: str,
        corpus_slug: Optional[str] = None,
        version_number: Optional[int] = None,
    ) -> Optional[Document]:
        """The document at this address, if ``user`` may read it there.

        A slug is unique per creator only, so a document is never looked up by its
        slug alone. ``owner_slug`` names the creator of the document, or of the
        corpus if there is one: anyone who may write to a corpus can add documents
        to it. If two of them share a slug there, the older one is meant.

        ``version_number`` can name an earlier version, which takes READ on that
        version itself. The slug may belong to any version of the document.
        For versioned links an independently readable tree takes priority over
        one opened only by corpus membership.
        """
        if corpus_slug is None:
            meant = Q(creator__slug=owner_slug, slug=document_slug)
            document = cls.filter_visible(Document, user).filter(meant).first()
            if document is None:
                cls.none_of(Document.objects.filter(meant), user)
            else:
                opened(user, Document, document.pk)
            return document
        meant = Q(creator__slug=owner_slug, slug=corpus_slug)
        corpus = cls.filter_visible(Corpus, user).filter(meant).first()
        if corpus is None:
            cls.none_of(Corpus.objects.filter(meant), user)
            return None
        document = cls._opened_in(user, corpus, document_slug, version_number)
        if document is None:
            filed = DocumentPath.objects.filter(
                corpus=corpus, is_deleted=False, document__slug=document_slug
            )
            if version_number is not None:
                trees = filed.values("document__version_tree_id")
                filed = DocumentPath.objects.filter(
                    corpus=corpus,
                    is_deleted=False,
                    document__version_tree_id__in=trees,
                    version_number=version_number,
                )
            named = Document.objects.filter(pk__in=filed.values("document_id"))
            cls.none_of(named, user)
        else:
            opened(user, Document, document.pk)
            opened(user, Corpus, corpus.pk)
        return document

    @classmethod
    def _opened_in(
        cls,
        user: Any,
        corpus: Corpus,
        document_slug: str,
        version_number: Optional[int],
    ) -> Optional[Document]:
        if version_number is None:
            address = (corpus.pk, document_slug)
            return cls.opened_by(user, [address]).get(address)

        paths = filed_documents(
            DocumentPath.objects.filter(corpus=corpus, is_deleted=False), user
        ).select_related("document")
        independent = cls.filter_visible(Document, user).filter(
            pk=OuterRef("document_id")
        )
        named = (
            paths.filter(document__slug=document_slug)
            .order_by(Exists(independent).desc(), "document_id")
            .first()
        )
        version = (
            named
            and paths.filter(
                document__version_tree_id=named.document.version_tree_id,
                version_number=version_number,
            ).first()
        )
        return version.document if version else None

    @classmethod
    def opened_by(
        cls, user: Any, addresses: Iterable[tuple[int, str]]
    ) -> dict[tuple[int, str], Document]:
        """What each ``(corpus ID, slug)`` opens. ``user`` must have READ on the corpus."""
        corpus_ids, slugs = map(set, zip(*addresses, strict=True))
        rows = covered_paths(user, corpus_ids).filter(document__slug__in=slugs)
        return {
            (row.corpus_id, str(row.document.slug)): row.document
            for row in rows.select_related("document").order_by("-document_id")
        }

    @classmethod
    def openable_in(cls, user: Any, corpus_id: int) -> QuerySet[DocumentPath]:
        """Live paths of a corpus to the documents that some address opens.

        Where the slug of a document means an older one, it takes READ on itself.
        """
        paths = readable_paths(user, corpus_id)
        older = paths.filter(
            document__slug=OuterRef("document__slug"),
            document_id__lt=OuterRef("document_id"),
        )
        return paths.filter(
            ~Exists(older) | Q(document__in=cls.filter_visible(Document, user))
        )

    @classmethod
    def corpuses_leading_to(
        cls,
        user: Any,
        documents: Iterable[Document],
        corpus_id: Optional[int] = None,
    ) -> dict[int, Corpus]:
        """By document ID, a corpus that ``user`` may read and that leads to it.

        ``corpus_id`` asks about that corpus only. Left out are documents whose slug
        means another document in the corpus.
        """
        slugs = {document.pk: str(document.slug) for document in documents}
        rows = DocumentPath.objects.live(
            document_id__in=slugs, corpus__in=cls.filter_visible(Corpus, user)
        )
        if corpus_id is not None:
            rows = rows.filter(corpus_id=corpus_id)
        found: dict[int, Corpus] = {}
        for row in rows.select_related("corpus__creator").order_by("pk"):
            found.setdefault(row.document_id, row.corpus)
        if not found:
            return {}
        opened = cls.opened_by(user, [(c.pk, slugs[pk]) for pk, c in found.items()])
        return {
            pk: corpus
            for pk, corpus in found.items()
            if (document := opened.get((corpus.pk, slugs[pk]))) and document.pk == pk
        }

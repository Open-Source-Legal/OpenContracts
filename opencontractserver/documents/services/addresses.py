"""Documents by the slugs in their URL."""

from collections.abc import Iterable
from typing import Any, Optional

from django.db.models import Exists, OuterRef, Q

from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization import opened
from opencontractserver.shared.services.authorization.corpuses import (
    ANY,
    covered_paths,
    readable_paths,
)

# The ID of a corpus, the slug of a document, and that of its creator if it is named.
AddressInCorpus = tuple[int, str, Optional[str]]


class DocumentAddressService(BaseService):
    """What ``/d/{owner}/{document}`` and ``/d/{owner}/{corpus}/{document}`` open.

    The second form can name the creator of the document in ``?creator=``. Links that are
    written now always do (``utils/frontend_paths.py``), older ones do not.
    """

    @classmethod
    def resolve(
        cls,
        user: Any,
        owner_slug: str,
        document_slug: str,
        corpus_slug: Optional[str] = None,
        version_number: Optional[int] = None,
        creator_slug: Optional[str] = None,
    ) -> Optional[Document]:
        """The document at this address, if ``user`` may read it there.

        A slug is unique per creator only, so a document is never looked up by its
        slug alone. ``owner_slug`` names the creator of the document, or of the
        corpus if there is one: anyone who may write to a corpus can add documents
        to it. ``creator_slug`` then names the creator of the document. Without it,
        if two of them share a slug there, the older one is meant. With it, no
        other document takes the place of one that is gone or hidden.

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
        address = (corpus.pk, document_slug, creator_slug or None)
        document = cls._opened_in(user, address, version_number)
        if document is None:
            filed = DocumentPath.objects.filter(
                cls._named(address), corpus=corpus, is_deleted=False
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

    @staticmethod
    def _named(address: AddressInCorpus) -> Q:
        """Paths to the documents that an address fits. Several, without the creator."""
        _, document_slug, creator_slug = address
        named = Q(document__slug=document_slug)
        return (
            named & Q(document__creator__slug=creator_slug) if creator_slug else named
        )

    @classmethod
    def _opened_in(
        cls, user: Any, address: AddressInCorpus, version_number: Optional[int]
    ) -> Optional[Document]:
        if version_number is None:
            return cls.opened_by(user, [address]).get(address)

        paths = readable_paths(user, address[0], own=True)
        paths = paths.filter(is_deleted=False).select_related("document")
        independent = cls.filter_visible(Document, user).filter(
            pk=OuterRef("document_id")
        )
        named = (
            paths.filter(cls._named(address))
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
        cls, user: Any, addresses: Iterable[AddressInCorpus]
    ) -> dict[AddressInCorpus, Document]:
        """What each address opens. ``user`` must have READ on the corpuses."""
        addresses = set(addresses)
        corpus_ids, slugs, _ = map(set, zip(*addresses, strict=True))
        rows = covered_paths(user, corpus_ids).filter(document__slug__in=slugs)
        found: dict[AddressInCorpus, Document] = {}
        for row in rows.select_related("document__creator").order_by("-document_id"):
            document = row.document
            for creator_slug in (document.creator.slug, None):
                found[row.corpus_id, str(document.slug), creator_slug] = document
        return {address: found[address] for address in addresses & found.keys()}

    @classmethod
    def corpuses_leading_to(
        cls,
        user: Any,
        documents: Iterable[Document],
        corpus_id: Optional[int] = None,
    ) -> dict[int, Corpus]:
        """By document ID, a corpus that ``user`` may read and that leads to it.

        ``corpus_id`` asks about that corpus only.
        """
        paths = readable_paths(user, ANY if corpus_id is None else corpus_id).filter(
            document_id__in={document.pk for document in documents}
        )
        found: dict[int, Corpus] = {}
        for path in paths.select_related("corpus__creator").order_by("pk"):
            found.setdefault(path.document_id, path.corpus)
        return found

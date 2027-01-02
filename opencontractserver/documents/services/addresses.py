"""Documents by the slugs in their URL."""

from collections import defaultdict
from collections.abc import Iterable, Sequence
from typing import Any, Optional

from django.db.models import Exists, OuterRef, Q, QuerySet

from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization import opened
from opencontractserver.shared.services.authorization.corpuses import (
    active_paths,
    covered_paths,
    readable_paths,
)
from opencontractserver.utils.frontend_paths import document_in_corpus_path

# The ID of a corpus, the slug of a document in it, and the slug of the creator of
# the document, where the link names them.
AddressInCorpus = tuple[int, str, Optional[str]]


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
        creator_slug: Optional[str] = None,
    ) -> Optional[Document]:
        """The document at this address, if ``user`` may read it there.

        A slug is unique per creator only, so a document is never looked up by its
        slug alone. ``owner_slug`` names the creator of the document, or of the
        corpus if there is one: anyone who may write to a corpus can add documents
        to it. ``creator_slug`` names the creator of the document there. Without it,
        a slug that several documents share means the oldest of them.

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
        creator_slug = creator_slug or None
        document = cls._opened_in(
            user, corpus, document_slug, version_number, creator_slug
        )
        if document is None:
            filed = DocumentPath.objects.filter(
                corpus=corpus, is_deleted=False, document__slug=document_slug
            )
            if creator_slug:
                filed = filed.filter(document__creator__slug=creator_slug)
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
        creator_slug: Optional[str],
    ) -> Optional[Document]:
        if version_number is None:
            address = (corpus.pk, document_slug, creator_slug)
            return cls.opened_by(user, [address]).get(address)

        paths = cls._versions_in(user, corpus.pk)
        independent = cls.filter_visible(Document, user).filter(
            pk=OuterRef("document_id")
        )
        named = (
            paths.filter(document__slug=document_slug)
            .select_related("document")
            .order_by(Exists(independent).desc(), "document_id")
        )
        if creator_slug:
            theirs = Q(document__creator__slug=creator_slug)
            row = named.filter(theirs).first()
            is_taken = DocumentPath.objects.filter(
                theirs, corpus=corpus, is_deleted=False, document__slug=document_slug
            )
            if row is None and not is_taken.exists():
                trees = paths.filter(theirs).values("document__version_tree_id")
                row = named.filter(document__version_tree_id__in=trees).first()
        else:
            row = named.first()
        version = (
            row
            and paths.filter(
                document__version_tree_id=row.document.version_tree_id,
                version_number=version_number,
            )
            .select_related("document")
            .first()
        )
        return version.document if version else None

    @staticmethod
    def _versions_in(user: Any, corpus_ids: Any) -> QuerySet[DocumentPath]:
        """Where documents are and were, as far as ``user`` can read those versions."""
        return readable_paths(user, corpus_ids, own=True).filter(is_deleted=False)

    @classmethod
    def opened_by(
        cls, user: Any, addresses: Iterable[AddressInCorpus]
    ) -> dict[AddressInCorpus, Document]:
        """What each address opens. ``user`` must have READ on the corpus.

        New versions belong to the creator of the first one, but older rows can differ.
        The creator of any version that ``user`` can read then names the document, unless
        that person has one of their own with the slug. An address of a document never
        means another one, also not to those who cannot read it.
        """
        addresses = set(addresses)
        if not addresses:
            return {}
        corpus_ids, slugs, _ = map(set, zip(*addresses, strict=True))
        rows = list(
            covered_paths(user, corpus_ids)
            .filter(document__slug__in=slugs)
            .select_related("document__creator")
            .order_by("-document_id")
        )
        # The oldest comes last, and stays.
        opened: dict[AddressInCorpus, Document] = {}
        for row in rows:
            slug = str(row.document.slug)
            opened[row.corpus_id, slug, None] = row.document
            opened[row.corpus_id, slug, row.document.creator.slug] = row.document

        unknown = {address for address in addresses - opened.keys() if address[2]}
        if unknown:
            taken = active_paths(corpus_ids).filter(
                document__slug__in={address[1] for address in unknown},
                document__creator__slug__in={address[2] for address in unknown},
            )
            unknown -= set(
                taken.values_list(
                    "corpus_id", "document__slug", "document__creator__slug"
                )
            )
        if unknown:
            creators = defaultdict(set)
            for corpus_id, tree, creator_slug in (
                cls._versions_in(user, corpus_ids)
                .filter(
                    document__version_tree_id__in={
                        row.document.version_tree_id for row in rows
                    },
                    document__creator__slug__in={address[2] for address in unknown},
                )
                .values_list(
                    "corpus_id", "document__version_tree_id", "document__creator__slug"
                )
            ):
                creators[corpus_id, tree].add(creator_slug)
            for row in rows:
                for creator_slug in creators[
                    row.corpus_id, row.document.version_tree_id
                ]:
                    address = (row.corpus_id, str(row.document.slug), creator_slug)
                    if address in unknown:
                        opened[address] = row.document
        return {address: opened[address] for address in addresses if address in opened}

    @classmethod
    def paths_in(
        cls, user: Any, filed: Sequence[tuple[Corpus, Document]]
    ) -> dict[tuple[int, int], Optional[str]]:
        """By corpus and document ID, the link that opens the document there.

        It names the creator of the document only where ``user`` can read another one
        with the slug, now or in an earlier version: a link can ask for a version too,
        and then the oldest document is not the one that the slug alone means. For a
        link that others follow too, always name the creator, because they can read
        other documents. Corpuses and documents come with their creators.
        """
        trees = defaultdict(set)
        for corpus_id, slug, tree in (
            cls._versions_in(user, {corpus.pk for corpus, _ in filed})
            .filter(document__slug__in={document.slug for _, document in filed})
            .values_list("corpus_id", "document__slug", "document__version_tree_id")
            if filed
            else ()
        ):
            trees[corpus_id, slug].add(tree)
        return {
            (corpus.pk, document.pk): document_in_corpus_path(
                corpus_creator_slug=corpus.creator.slug,
                corpus_slug=corpus.slug,
                document_slug=document.slug,
                document_creator_slug=(
                    document.creator.slug
                    if len(trees[corpus.pk, document.slug]) > 1
                    else None
                ),
            )
            for corpus, document in filed
        }

    @classmethod
    def openable_in(cls, user: Any, corpus_id: int) -> QuerySet[DocumentPath]:
        """Live paths of a corpus to the documents that ``user`` can open there."""
        return readable_paths(user, corpus_id)

    @classmethod
    def corpuses_leading_to(
        cls,
        user: Any,
        documents: Iterable[Document],
        corpus_id: Optional[int] = None,
    ) -> dict[int, Corpus]:
        """By document ID, a corpus that ``user`` may read and that leads to it.

        ``corpus_id`` asks about that corpus only. A link there has to name the creator
        of the document, because others in the corpus can share its slug.
        """
        rows = (
            readable_paths(user)
            if corpus_id is None
            else readable_paths(user, corpus_id)
        )
        rows = rows.filter(document_id__in={document.pk for document in documents})
        found: dict[int, Corpus] = {}
        for row in rows.select_related("corpus__creator").order_by("pk"):
            found.setdefault(row.document_id, row.corpus)
        return found

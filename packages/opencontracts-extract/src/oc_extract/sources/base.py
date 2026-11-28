"""The contract an "OpenContracts-compatible API" must satisfy.

A source surfaces fieldsets, documents, document text and annotations —
structural and non-structural, linked by ``parent_id`` into hierarchies.
Semantic search is optional. Anything that can implement these few methods
(the OpenContracts GraphQL API, a static export, another document store)
can feed the extraction runner.
"""

from __future__ import annotations

import abc
from dataclasses import dataclass
from types import TracebackType

from oc_extract.models import Annotation, Document, ExtractTarget, Fieldset


class SourceError(RuntimeError):
    """The source failed to answer (transport, auth or server error)."""


class NotFoundError(SourceError):
    """The requested object does not exist or is not visible to the caller.

    Mirrors the server's IDOR-safe contract: "missing" and "forbidden" are
    indistinguishable.
    """


@dataclass(frozen=True)
class DocumentSelection:
    """Which documents to run over.

    ``corpus_id`` alone selects every document in the corpus;
    ``document_ids`` alone (or with ``corpus_id`` for corpus-scoped
    annotations) selects specific documents.
    """

    corpus_id: str | None = None
    document_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.corpus_id and not self.document_ids:
            raise ValueError("Select a corpus, one or more documents, or both.")


class DocumentSource(abc.ABC):
    """Async access to an OpenContracts-compatible document store."""

    #: Whether :meth:`semantic_search` is implemented.
    supports_semantic_search: bool = False

    @abc.abstractmethod
    async def get_fieldset(self, fieldset_id: str) -> Fieldset:
        """The fieldset and its columns, in configured order."""

    @abc.abstractmethod
    async def get_extract(self, extract_id: str) -> ExtractTarget:
        """The fieldset, corpus and documents of an existing extract."""

    @abc.abstractmethod
    async def list_documents(self, selection: DocumentSelection) -> list[Document]:
        """Documents matching ``selection`` that the caller can read."""

    @abc.abstractmethod
    async def get_document_text(self, document: Document) -> str:
        """The plain-text extract, or ``""`` when the document has none."""

    @abc.abstractmethod
    async def get_annotations(
        self, document: Document, corpus_id: str | None
    ) -> list[Annotation]:
        """All annotations of the document (structural and non-structural).

        ``corpus_id`` scopes non-structural annotations, which belong to a
        corpus; structural annotations are shared across corpora.
        """

    async def semantic_search(
        self,
        document: Document,
        query: str,
        *,
        corpus_id: str | None,
        limit: int,
    ) -> list[tuple[str, float]]:
        """``(annotation_id, similarity)`` pairs, best first."""
        raise NotImplementedError(f"{type(self).__name__} has no semantic search")

    async def aclose(self) -> None:
        """Release network resources. Safe to call more than once."""

    async def __aenter__(self) -> DocumentSource:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

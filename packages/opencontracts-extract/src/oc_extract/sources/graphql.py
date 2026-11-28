""":class:`DocumentSource` backed by the OpenContracts GraphQL API.

Uses only long-standing, public query fields of the golden SDL
(``config/graphql/schema.graphql``):

* ``fieldset(id) { fullColumnList }`` — the columns to extract;
* ``documents(inCorpusWithId:)`` / ``document(id)`` / ``extract(id)`` — the
  documents to run over;
* ``document { allAnnotations(corpusId:) }`` — structural *and*
  non-structural annotations, each with ``parent { id }`` for the hierarchy;
* ``document { txtExtractFile }`` — the plain-text extract (a media URL);
* ``semanticSearch(documentId:, corpusId:)`` — optional vector retrieval.

Authentication rides the ``Authorization`` header with any scheme the server
accepts (``Bearer`` JWT, ``KEY`` API key, ``Automation`` credential). The
header is never sent to another origin, so signed storage URLs (S3/GCS) for
document text keep working and never see the token.
"""

from __future__ import annotations

import asyncio
import base64
import logging
from collections.abc import Sequence
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from oc_extract.constants import (
    AUTH_SCHEMES,
    DEFAULT_AUTH_SCHEME,
    DEFAULT_EXTRACT_TASK_NAME,
    GRAPHQL_PAGE_SIZE,
    GRAPHQL_PATH,
    HTTP_MAX_RETRIES,
    HTTP_RETRY_BACKOFF_SECONDS,
    HTTP_RETRY_STATUS_CODES,
    HTTP_TIMEOUT_SECONDS,
    SEMANTIC_SEARCH_MAX_LIMIT,
)
from oc_extract.models import Annotation, Column, Document, ExtractTarget, Fieldset
from oc_extract.sources.base import (
    DocumentSelection,
    DocumentSource,
    NotFoundError,
    SourceError,
)

logger = logging.getLogger(__name__)

_DOCUMENT_FIELDS = "id title fileType pageCount txtExtractFile"

FIELDSET_QUERY = """
query OcExtractFieldset($id: ID!) {
  fieldset(id: $id) {
    id
    name
    description
    fullColumnList {
      id name query matchText mustContainText outputType limitToLabel
      instructions extractIsList isManualEntry taskName displayOrder
    }
  }
}
"""

EXTRACT_QUERY = f"""
query OcExtractExtract($id: ID!) {{
  extract(id: $id) {{
    id
    name
    fieldset {{ id }}
    corpus {{ id }}
    fullDocumentList {{ {_DOCUMENT_FIELDS} }}
  }}
}}
"""

CORPUS_DOCUMENTS_QUERY = f"""
query OcExtractCorpusDocuments($corpusId: String!, $first: Int!, $after: String) {{
  documents(inCorpusWithId: $corpusId, first: $first, after: $after) {{
    pageInfo {{ hasNextPage endCursor }}
    edges {{ node {{ {_DOCUMENT_FIELDS} }} }}
  }}
}}
"""

ANNOTATIONS_QUERY = """
query OcExtractAnnotations($documentId: ID!, $corpusId: ID) {
  document(id: $documentId) {
    id
    allAnnotations(corpusId: $corpusId) {
      id rawText page structural annotationType longDescription
      parent { id }
      annotationLabel { text labelType }
    }
  }
}
"""

SEMANTIC_SEARCH_QUERY = """
query OcExtractSemanticSearch(
  $query: String!, $documentId: ID, $corpusId: ID, $limit: Int
) {
  semanticSearch(
    query: $query, documentId: $documentId, corpusId: $corpusId, limit: $limit
  ) {
    similarityScore
    annotation { id }
  }
}
"""

_NOT_FOUND_MARKERS = ("does not exist", "not found", "matching query")


def to_global_id(type_name: str, value: str) -> str:
    """Accept a Relay global id as-is; encode a bare numeric primary key."""
    value = str(value).strip()
    if value.isdigit():
        return base64.b64encode(f"{type_name}:{value}".encode()).decode()
    return value


def graphql_endpoint(api_url: str) -> str:
    """``https://host`` / ``https://host/graphql`` → ``https://host/graphql/``."""
    base = api_url.strip().rstrip("/")
    if base.endswith(GRAPHQL_PATH.rstrip("/")):
        return base + "/"
    return base + GRAPHQL_PATH


def _origin(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    return parts.scheme.lower(), parts.netloc.lower()


def _document(node: dict[str, Any]) -> Document:
    return Document(
        id=node["id"],
        title=node.get("title"),
        file_type=node.get("fileType"),
        page_count=node.get("pageCount"),
        text_url=node.get("txtExtractFile") or None,
    )


def _column(node: dict[str, Any]) -> Column:
    return Column(
        id=node["id"],
        name=node.get("name") or "",
        query=node.get("query"),
        match_text=node.get("matchText"),
        must_contain_text=node.get("mustContainText"),
        limit_to_label=node.get("limitToLabel"),
        instructions=node.get("instructions"),
        output_type=node.get("outputType") or "str",
        extract_is_list=bool(node.get("extractIsList")),
        is_manual_entry=bool(node.get("isManualEntry")),
        task_name=node.get("taskName") or DEFAULT_EXTRACT_TASK_NAME,
        display_order=node.get("displayOrder") or 0,
    )


def _annotation(node: dict[str, Any]) -> Annotation:
    label = node.get("annotationLabel") or {}
    parent = node.get("parent") or {}
    return Annotation(
        id=node["id"],
        raw_text=node.get("rawText") or "",
        page=node.get("page") or 0,
        structural=bool(node.get("structural")),
        label=label.get("text"),
        label_type=label.get("labelType"),
        annotation_type=node.get("annotationType"),
        parent_id=parent.get("id"),
        long_description=node.get("longDescription"),
    )


class OpenContractsGraphQLSource(DocumentSource):
    """Read fieldsets, documents and annotations from an OpenContracts server."""

    supports_semantic_search = True

    def __init__(
        self,
        api_url: str,
        *,
        token: str | None = None,
        auth_scheme: str = DEFAULT_AUTH_SCHEME,
        http_client: httpx.AsyncClient | None = None,
        timeout: float = HTTP_TIMEOUT_SECONDS,
        max_retries: int = HTTP_MAX_RETRIES,
        retry_backoff: float = HTTP_RETRY_BACKOFF_SECONDS,
        page_size: int = GRAPHQL_PAGE_SIZE,
        semantic_search: bool = True,
    ) -> None:
        if auth_scheme not in AUTH_SCHEMES:
            raise ValueError(f"auth_scheme must be one of {', '.join(AUTH_SCHEMES)}")
        self.endpoint = graphql_endpoint(api_url)
        self._origin = _origin(self.endpoint)
        self._auth_headers = (
            {"Authorization": f"{auth_scheme} {token}"} if token else {}
        )
        self._owns_client = http_client is None
        self._http = http_client or httpx.AsyncClient(
            timeout=timeout, follow_redirects=True
        )
        self._max_retries = max_retries
        self._retry_backoff = retry_backoff
        self._page_size = page_size
        self.supports_semantic_search = semantic_search

    # ------------------------------------------------------------------
    # Transport
    # ------------------------------------------------------------------

    async def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        same_origin = _origin(url) == self._origin
        headers = {**kwargs.pop("headers", {})}
        if same_origin:
            headers.update(self._auth_headers)
        attempt = 0
        while True:
            try:
                response = await self._http.request(
                    method, url, headers=headers, **kwargs
                )
            except httpx.TransportError as exc:
                if attempt >= self._max_retries:
                    raise SourceError(f"{method} {url} failed: {exc}") from exc
            else:
                if response.status_code not in HTTP_RETRY_STATUS_CODES:
                    return self._check_status(response)
                if attempt >= self._max_retries:
                    return self._check_status(response)
            delay = self._retry_backoff * (2**attempt)
            attempt += 1
            logger.warning("Retrying %s %s in %.1fs", method, url, delay)
            await asyncio.sleep(delay)

    @staticmethod
    def _check_status(response: httpx.Response) -> httpx.Response:
        if response.status_code in (401, 403):
            raise SourceError(
                f"Authentication failed ({response.status_code}) for "
                f"{response.request.url}: check the token and auth scheme."
            )
        if response.status_code == 404:
            raise NotFoundError(f"Not found: {response.request.url}")
        if response.is_error:
            raise SourceError(
                f"HTTP {response.status_code} from {response.request.url}: "
                f"{response.text[:500]}"
            )
        return response

    async def execute(
        self, query: str, variables: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Run a GraphQL operation and return its ``data``; errors raise."""
        response = await self._send(
            "POST", self.endpoint, json={"query": query, "variables": variables or {}}
        )
        try:
            payload = response.json()
        except ValueError as exc:
            raise SourceError(
                f"Non-JSON response from {self.endpoint}: {response.text[:200]}"
            ) from exc
        errors = payload.get("errors") or []
        if errors:
            messages = "; ".join(str(e.get("message", e)) for e in errors)
            if any(m in messages.lower() for m in _NOT_FOUND_MARKERS):
                raise NotFoundError(messages)
            raise SourceError(f"GraphQL error: {messages}")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise SourceError("GraphQL response carried no data")
        return data

    # ------------------------------------------------------------------
    # DocumentSource
    # ------------------------------------------------------------------

    async def get_fieldset(self, fieldset_id: str) -> Fieldset:
        data = await self.execute(
            FIELDSET_QUERY, {"id": to_global_id("FieldsetType", fieldset_id)}
        )
        node = data.get("fieldset")
        if not node:
            raise NotFoundError(f"Fieldset {fieldset_id} not found")
        return Fieldset(
            id=node["id"],
            name=node.get("name") or "",
            description=node.get("description") or "",
            columns=tuple(_column(c) for c in node.get("fullColumnList") or [] if c),
        )

    async def get_extract(self, extract_id: str) -> ExtractTarget:
        data = await self.execute(
            EXTRACT_QUERY, {"id": to_global_id("ExtractType", extract_id)}
        )
        node = data.get("extract")
        if not node:
            raise NotFoundError(f"Extract {extract_id} not found")
        return ExtractTarget(
            id=node["id"],
            name=node.get("name") or "",
            fieldset_id=node["fieldset"]["id"],
            corpus_id=(node.get("corpus") or {}).get("id"),
            documents=tuple(
                _document(d) for d in node.get("fullDocumentList") or [] if d
            ),
        )

    async def list_documents(self, selection: DocumentSelection) -> list[Document]:
        if selection.document_ids:
            return await self._documents_by_id(selection.document_ids)
        assert selection.corpus_id is not None  # guaranteed by DocumentSelection
        corpus_id = to_global_id("CorpusType", selection.corpus_id)
        documents: list[Document] = []
        cursor: str | None = None
        while True:
            data = await self.execute(
                CORPUS_DOCUMENTS_QUERY,
                {"corpusId": corpus_id, "first": self._page_size, "after": cursor},
            )
            connection = data.get("documents") or {}
            documents.extend(
                _document(edge["node"])
                for edge in connection.get("edges") or []
                if edge and edge.get("node")
            )
            page_info = connection.get("pageInfo") or {}
            if not page_info.get("hasNextPage"):
                return documents
            cursor = page_info.get("endCursor")

    async def _documents_by_id(self, document_ids: Sequence[str]) -> list[Document]:
        # Alias-batch ``document(id:)`` lookups: one round trip per page.
        global_ids = [to_global_id("DocumentType", i) for i in document_ids]
        documents: list[Document] = []
        for offset in range(0, len(global_ids), self._page_size):
            batch = global_ids[offset : offset + self._page_size]
            variables = {f"id{n}": gid for n, gid in enumerate(batch)}
            params = ", ".join(f"$id{n}: ID!" for n in range(len(batch)))
            fields = " ".join(
                f"d{n}: document(id: $id{n}) {{ {_DOCUMENT_FIELDS} }}"
                for n in range(len(batch))
            )
            data = await self.execute(
                f"query OcExtractDocuments({params}) {{ {fields} }}", variables
            )
            missing = [batch[n] for n in range(len(batch)) if not data.get(f"d{n}")]
            if missing:
                raise NotFoundError(f"Documents not found: {', '.join(missing)}")
            documents.extend(_document(data[f"d{n}"]) for n in range(len(batch)))
        return documents

    async def get_document_text(self, document: Document) -> str:
        if not document.text_url:
            return ""
        url = urljoin(f"{self._origin[0]}://{self._origin[1]}/", document.text_url)
        response = await self._send("GET", url)
        return response.content.decode("utf-8", errors="replace")

    async def get_annotations(
        self, document: Document, corpus_id: str | None
    ) -> list[Annotation]:
        data = await self.execute(
            ANNOTATIONS_QUERY,
            {
                "documentId": document.id,
                "corpusId": (
                    to_global_id("CorpusType", corpus_id) if corpus_id else None
                ),
            },
        )
        node = data.get("document")
        if not node:
            raise NotFoundError(f"Document {document.id} not found")
        return [_annotation(a) for a in node.get("allAnnotations") or [] if a]

    async def semantic_search(
        self,
        document: Document,
        query: str,
        *,
        corpus_id: str | None,
        limit: int,
    ) -> list[tuple[str, float]]:
        if not self.supports_semantic_search:
            return await super().semantic_search(
                document, query, corpus_id=corpus_id, limit=limit
            )
        data = await self.execute(
            SEMANTIC_SEARCH_QUERY,
            {
                "query": query,
                "documentId": document.id,
                "corpusId": (
                    to_global_id("CorpusType", corpus_id) if corpus_id else None
                ),
                "limit": max(1, min(limit, SEMANTIC_SEARCH_MAX_LIMIT)),
            },
        )
        return [
            (hit["annotation"]["id"], float(hit.get("similarityScore") or 0.0))
            for hit in data.get("semanticSearch") or []
            if hit and hit.get("annotation")
        ]

    async def aclose(self) -> None:
        if self._owns_client:
            await self._http.aclose()

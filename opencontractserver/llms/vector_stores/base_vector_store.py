"""Shared base for OpenContracts vector stores.

Centralises the pieces every vector store needs:

- Embedder/dim resolution from ``corpus_id`` or explicit ``embedder_path``.
- The search scope: ``_retrievable(Model)`` is the only place a store learns
  which rows it may rank. Stores hold no permission rules of their own.
- Sync + async query-embedding generation.
"""

from __future__ import annotations

import logging
from typing import Any

from django.contrib.auth import get_user_model

from opencontractserver.constants.search import VALID_EMBEDDING_DIMS
from opencontractserver.shared.services import BaseService
from opencontractserver.utils.embeddings import (
    agenerate_embeddings_from_text,
    generate_embeddings_from_text,
    get_embedder,
)

User = get_user_model()
_logger = logging.getLogger(__name__)


class BaseVectorStore:
    """Permissioning + embedder plumbing shared across vector stores."""

    def __init__(
        self,
        *,
        user_id: str | int | None = None,
        corpus_id: str | int | None = None,
        document_id: str | int | None = None,
        embedder_path: str | None = None,
        embed_dim: int = 384,
    ) -> None:
        if embedder_path is None and corpus_id is None:
            raise ValueError(
                f"{type(self).__name__} requires either 'corpus_id' to "
                "derive an embedder or an explicit 'embedder_path' override."
            )
        self.user_id = user_id
        self.corpus_id = corpus_id
        self.document_id = document_id
        # Superseded document versions are searchable only on request.
        self.history = False
        self.embed_dim = embed_dim

        if embedder_path is not None:
            embedder_class, detected_embedder_path = get_embedder(
                embedder_path=embedder_path,
            )
        else:
            embedder_class, detected_embedder_path = get_embedder(
                corpus_id=corpus_id,
            )
        if detected_embedder_path is None:
            raise ValueError(
                f"get_embedder() resolved no embedder_path for "
                f"{type(self).__name__}; check corpus.preferred_embedder or "
                "the global default."
            )
        self.embedder_path: str = detected_embedder_path

        if self.embed_dim not in VALID_EMBEDDING_DIMS:
            self.embed_dim = getattr(embedder_class, "vector_size", 768)

    # ------------------------------------------------------------------ #
    # Search scope
    # ------------------------------------------------------------------ #
    def _resolve_user_sync(self) -> tuple[Any | None, bool]:
        """Return (user, user_invalid). ``user_invalid`` ⇒ caller denies."""
        if not self.user_id:
            return None, False
        try:
            return User.objects.get(id=self.user_id), False
        except User.DoesNotExist:
            _logger.warning("User ID %s not found", self.user_id)
            return None, True

    def _retrievable(self, model: Any) -> Any:
        """Rows of ``model`` this store may search.

        The whole permission decision is ``BaseService.filter_retrievable``.
        A store adds relevance filters to this queryset and never widens it.
        An unknown user, a missing document or corpus and a forbidden one all
        yield no rows, so the three cases look the same to the caller.
        """
        user, user_invalid = self._resolve_user_sync()
        if user_invalid:
            return model.objects.none()
        return BaseService.filter_retrievable(model, user, **self._scope)

    @property
    def _scope(self) -> dict[str, Any]:
        """The corpus, document and version range this store searches."""
        return {
            "corpus_id": self.corpus_id,
            "document_id": self.document_id,
            "history": self.history,
        }

    # ------------------------------------------------------------------ #
    # Query embedding generation
    # ------------------------------------------------------------------ #
    def _generate_query_embedding(self, query_text: str) -> list[float] | None:
        _, vector = generate_embeddings_from_text(
            query_text, embedder_path=self.embedder_path
        )
        if vector is None:
            _logger.warning(
                "Failed to generate query embedding (embedder=%s, query='%s...')",
                self.embedder_path,
                query_text[:50],
            )
        return vector

    async def _agenerate_query_embedding(self, query_text: str) -> list[float] | None:
        _, vector = await agenerate_embeddings_from_text(
            query_text, embedder_path=self.embedder_path
        )
        if vector is None:
            _logger.warning(
                "Failed to generate async query embedding (embedder=%s, "
                "query='%s...')",
                self.embedder_path,
                query_text[:50],
            )
        return vector


__all__ = ["BaseVectorStore"]

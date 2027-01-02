"""Validate precomputed worker vectors at intake and again before storage."""

from typing import Any

from django.conf import settings

from opencontractserver.constants.embeddings import MICROSERVICE_EMBEDDER_PATH
from opencontractserver.constants.search import DIM_TO_FIELD_MAP
from opencontractserver.documents.readiness import (
    ReadinessUnavailable,
    configured_embedder,
)
from opencontractserver.utils.embedding_validation import usable_vector
from opencontractserver.utils.public_errors import PublicError


class WorkerEmbeddingError(PublicError):
    """Why precomputed vectors were rejected; only these codes reach the worker."""

    default_code = "invalid_embeddings"
    public_codes = frozenset(
        {
            "annotation_embeddings_not_object",
            "embedder_path_required",
            "embeddings_not_object",
            "invalid_embedding_vector",
            "model_identity_mismatch",
            "no_precomputed_vectors",
            "provider_configuration_unavailable",
            "provider_model_revision_required",
            "unsupported_embedding_dimension",
        }
    )


def verify_worker_embeddings(payload: dict[str, Any]) -> tuple[str, int, str]:
    """Require an operator-pinned model and validate the entire payload before writing."""
    if not isinstance(payload, dict):
        raise WorkerEmbeddingError("embeddings_not_object")
    path = payload.get("embedder_path")
    if not isinstance(path, str) or not path.strip():
        raise WorkerEmbeddingError("embedder_path_required")
    vectors = payload.get("annotation_embeddings", {})
    if not isinstance(vectors, dict):
        raise WorkerEmbeddingError("annotation_embeddings_not_object")
    document = payload.get("document_embedding")
    if document is None and not vectors:
        # Omit embeddings entirely to use server inference.
        raise WorkerEmbeddingError("no_precomputed_vectors")

    # Only resolve an operator-configured path, or the built-in microservice
    # whose revision can also be pinned through the pipeline settings.
    revision = settings.EMBEDDING_MODEL_REVISIONS.get(path)
    if not revision and path != MICROSERVICE_EMBEDDER_PATH:
        raise WorkerEmbeddingError("provider_model_revision_required")
    try:
        _, provider, fingerprint = configured_embedder(path=path)
    except ReadinessUnavailable as exc:
        raise WorkerEmbeddingError("provider_configuration_unavailable") from exc
    if path == MICROSERVICE_EMBEDDER_PATH:
        revision = (
            getattr(provider.settings, "embedding_model_revision", None) or revision
        )
    if not isinstance(revision, str) or not revision.strip():
        # Only the operator can fix this; no model_identity would match.
        raise WorkerEmbeddingError("provider_model_revision_required")
    if payload.get("model_identity") != revision:
        raise WorkerEmbeddingError("model_identity_mismatch")

    def check(vector):
        if isinstance(vector, list) and len(vector) not in DIM_TO_FIELD_MAP:
            raise WorkerEmbeddingError("unsupported_embedding_dimension")
        if not usable_vector(vector, provider.vector_size):
            # Finite, nonzero and of the provider's dimension.
            raise WorkerEmbeddingError("invalid_embedding_vector")

    if document is not None:
        check(document)
    for vector in vectors.values():
        check(vector)
    return path, provider.vector_size, fingerprint

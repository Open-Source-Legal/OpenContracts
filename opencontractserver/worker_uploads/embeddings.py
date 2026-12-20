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


def verify_worker_embeddings(payload: dict[str, Any]) -> tuple[str, int, str]:
    """Require an operator-pinned model and validate the entire payload before writing."""
    if not isinstance(payload, dict):
        raise ValueError("embeddings must be a JSON object.")
    path = payload.get("embedder_path")
    if not isinstance(path, str) or not path.strip():
        raise ValueError("embeddings.embedder_path is required.")
    vectors = payload.get("annotation_embeddings", {})
    if not isinstance(vectors, dict):
        raise ValueError("embeddings.annotation_embeddings must be a dict.")
    document = payload.get("document_embedding")
    if document is None and not vectors:
        raise ValueError(
            "No precomputed vectors supplied. Omit embeddings for server inference."
        )

    # Only resolve an operator-configured path, or the built-in microservice
    # whose revision can also be pinned through the pipeline settings.
    revision = settings.EMBEDDING_MODEL_REVISIONS.get(path)
    if not revision and path != MICROSERVICE_EMBEDDER_PATH:
        raise ValueError("No model revision configured for embeddings.embedder_path.")
    try:
        _, provider, fingerprint = configured_embedder(path=path)
    except ReadinessUnavailable as exc:
        raise ValueError("Cannot verify the worker embedder configuration.") from exc
    if path == MICROSERVICE_EMBEDDER_PATH:
        revision = (
            getattr(provider.settings, "embedding_model_revision", None) or revision
        )
    if (
        not isinstance(revision, str)
        or not revision.strip()
        or payload.get("model_identity") != revision
    ):
        raise ValueError(
            "embeddings.model_identity must match the configured model revision."
        )

    def check(vector, field):
        if isinstance(vector, list) and len(vector) not in DIM_TO_FIELD_MAP:
            raise ValueError(f"{field} has unsupported dimension {len(vector)}.")
        if not usable_vector(vector, provider.vector_size):
            raise ValueError(
                f"{field} requires a finite nonzero vector of dimension {provider.vector_size}."
            )

    if document is not None:
        check(document, "embeddings.document_embedding")
    for vector in vectors.values():
        check(vector, "embeddings.annotation_embeddings")
    return path, provider.vector_size, fingerprint

"""Identify the settings snapshot that actually produced a vector."""

import dataclasses
import hashlib
import json
import logging

from django.conf import settings

from opencontractserver.constants.embeddings import MICROSERVICE_EMBEDDER_PATH

logger = logging.getLogger(__name__)


def embedding_configuration(embedder) -> str:
    """Hash model, dimension and non-secret settings; never expose credentials.

    Operators must update the component's model revision or
    EMBEDDING_MODEL_REVISIONS when a service changes its model in place.
    """
    path = f"{type(embedder).__module__}.{type(embedder).__name__}"
    config = embedder.get_component_settings()
    if dataclasses.is_dataclass(embedder.settings) and not isinstance(
        embedder.settings, type
    ):
        config = {**dataclasses.asdict(embedder.settings), **config}
    schema = embedder.get_settings_schema()
    config = {
        key: value
        for key, value in config.items()
        if schema.get(key, {}).get("setting_type") != "secret"
        and not any(
            word in key.lower() for word in ("key", "token", "secret", "password")
        )
    }
    if path == MICROSERVICE_EMBEDDER_PATH:
        # Billing does not alter vectors. Preserve legacy identities until the
        # operator supplies the newly supported model revision setting.
        config.pop("no_external_provider_fees", None)
        # The bulk pool is ingest routing; it must serve the same model.
        config.pop("embeddings_microservice_url_bulk", None)
        if not config.get("embedding_model_revision"):
            config.pop("embedding_model_revision", None)
    payload = [
        path,
        embedder.vector_size,
        config,
        getattr(settings, "EMBEDDING_MODEL_REVISIONS", {}).get(path, ""),
    ]
    try:
        encoded = json.dumps(payload, sort_keys=True).encode()
    except (TypeError, ValueError):
        logger.warning("Cannot fingerprint settings for embedder %s", path)
        return ""
    return hashlib.sha256(encoded).hexdigest()


def valid_embeddings(path, dimension, configuration):
    """pgvector enforces finite values/dimension; cosine search also needs nonzero vectors."""
    from django.db.models import F, FloatField, Func

    from opencontractserver.annotations.models import Embedding
    from opencontractserver.constants.search import DIM_TO_FIELD_MAP

    if not configuration:
        # Empty fingerprints represent unverified vectors, never readiness.
        raise ValueError("valid_embeddings requires a configuration fingerprint")
    field = DIM_TO_FIELD_MAP[dimension]
    return (
        Embedding.objects.filter(
            embedder_path=path,
            configuration=configuration,
            **{f"{field}__isnull": False},
        )
        .annotate(
            _norm=Func(F(field), function="vector_norm", output_field=FloatField())
        )
        .filter(_norm__gt=0)
    )


def embeddable_annotations(annotations, *, include_images=False):
    """Keep nonblank text and, for multimodal embedders, image annotations."""
    from django.db.models import Q

    from opencontractserver.constants.embeddings import BLANK_TEXT_SQL_PATTERN
    from opencontractserver.types.enums import ContentModality

    blank = Q(raw_text__isnull=True) | Q(raw_text__regex=BLANK_TEXT_SQL_PATTERN)
    if include_images:
        blank &= ~Q(content_modalities__contains=[ContentModality.IMAGE.value])
    return annotations.exclude(blank)


def embedding_target(path: str) -> tuple[str, int | None, bool]:
    """Resolve the fingerprint, dimension and image support from one provider."""
    from opencontractserver.pipeline.base.embedder import BaseEmbedder
    from opencontractserver.pipeline.utils import (
        get_component_by_name,
        get_embedder_instance,
    )

    try:
        cls = get_component_by_name(path)
        if not issubclass(cls, BaseEmbedder):
            return "", None, False
        instance = get_embedder_instance(cls)
        return (
            embedding_configuration(instance),
            instance.vector_size,
            instance.is_multimodal and instance.supports_images,
        )
    except Exception:
        logger.warning(
            "Could not resolve embedding settings for %s", path, exc_info=True
        )
        return "", None, False


def search_identity(path: str) -> tuple[str, int | None]:
    """An unknown identity cannot match any stored vector."""
    fingerprint, dimension, _ = embedding_target(path)
    return fingerprint, dimension


def search_configurations(path: str, dimension: int) -> list[str]:
    """An empty IN list short-circuits the query without matching blank rows."""
    fingerprint, size = search_identity(path)
    return [fingerprint] if fingerprint and size == dimension else []

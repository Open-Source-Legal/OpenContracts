"""Text embedder that runs a small ONNX model in this process.

The lite run profile's replacement for the sentence-transformer microservice:
`fastembed <https://github.com/qdrant/fastembed>`_ runs the model on ONNX
Runtime (CPU, no PyTorch), so semantic search works with no sidecar container.

``fastembed`` is an optional dependency (``requirements/lite.txt``), imported on
first use. The model is downloaded once into ``LOCAL_EMBEDDER_CACHE_DIR``; bake
that directory into an image to run offline. A desktop build ships the default
model in a read-only ``LOCAL_EMBEDDER_BUNDLED_DIR`` instead, so that another model
can still be downloaded.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from typing import Any

from django.conf import settings as django_settings

from opencontractserver.constants.embeddings import (
    LOCAL_ONNX_EMBEDDER_BATCH_SIZE,
    LOCAL_ONNX_EMBEDDER_MODEL,
    LOCAL_ONNX_EMBEDDER_VECTOR_SIZE,
)
from opencontractserver.pipeline.base.embedder import BaseEmbedder
from opencontractserver.pipeline.base.file_types import FileTypeEnum
from opencontractserver.pipeline.base.settings_schema import (
    PipelineSetting,
    SettingType,
)

logger = logging.getLogger(__name__)

# One loaded model per name for the whole process: loading costs seconds and
# ~100 MB, and ONNX Runtime sessions are safe to share across threads.
_models: dict[str, Any] = {}
_models_lock = threading.Lock()


def _load_model(model_name: str) -> Any:
    with _models_lock:
        if model_name not in _models:
            from fastembed import TextEmbedding

            bundled_dir = getattr(django_settings, "LOCAL_EMBEDDER_BUNDLED_DIR", None)
            options: dict[str, Any]
            if bundled_dir and model_name == LOCAL_ONNX_EMBEDDER_MODEL:
                options = {"cache_dir": bundled_dir, "local_files_only": True}
            else:
                options = {
                    "cache_dir": getattr(
                        django_settings, "LOCAL_EMBEDDER_CACHE_DIR", None
                    )
                }
            logger.info("Loading local embedding model %s", model_name)
            _models[model_name] = TextEmbedding(model_name, **options)
        return _models[model_name]


class LocalOnnxEmbedder(BaseEmbedder):
    """Embeds text in-process with an ONNX sentence-embedding model."""

    title = "Local ONNX Embedder (in-process)"
    description = (
        "Generates text embeddings inside the server process with a small "
        "ONNX model (fastembed). No embedder microservice required."
    )
    author = "OpenContracts Team"
    dependencies = ["fastembed"]
    vector_size = LOCAL_ONNX_EMBEDDER_VECTOR_SIZE
    supported_file_types = [
        FileTypeEnum.PDF,
        FileTypeEnum.TXT,
        FileTypeEnum.DOCX,
    ]
    api_batch_size = LOCAL_ONNX_EMBEDDER_BATCH_SIZE

    @dataclass
    class Settings:
        """Configuration schema for LocalOnnxEmbedder."""

        model_name: str = field(
            default=LOCAL_ONNX_EMBEDDER_MODEL,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description=(
                        "fastembed model name. It must produce "
                        f"{LOCAL_ONNX_EMBEDDER_VECTOR_SIZE}-dimensional vectors."
                    ),
                    env_var="LOCAL_EMBEDDER_MODEL",
                )
            },
        )

    def _model(self, all_kwargs: dict) -> Any:
        settings = self.settings if self.settings is not None else self.Settings()
        return _load_model(all_kwargs.get("model_name") or settings.model_name)

    def _embed_text_impl(self, text: str, **all_kwargs) -> list[float] | None:
        vectors = self.embed_texts_batch([text], **all_kwargs)
        return vectors[0] if vectors else None

    def embed_texts_batch(
        self, texts: list[str], **direct_kwargs
    ) -> list[list[float] | None] | None:
        if not texts:
            return []
        try:
            model = self._model(direct_kwargs)
            return [vector.tolist() for vector in model.embed(texts)]
        except Exception as exc:
            logger.error(
                "LocalOnnxEmbedder failed to embed %d text(s): %s", len(texts), exc
            )
            return None

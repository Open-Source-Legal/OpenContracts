"""Resolvable providers for tests that store synthetic vectors directly."""

from opencontractserver.pipeline.embedders.test_embedder import TestEmbedder
from opencontractserver.pipeline.utils import get_component_by_name
from opencontractserver.utils.embedding_identity import embedding_configuration


class AlternateEmbedder(TestEmbedder):
    """Second provider in the same dimension."""


class Embedder768(TestEmbedder):
    vector_size = 768


class Embedder1536(TestEmbedder):
    vector_size = 1536


class Embedder2048(TestEmbedder):
    vector_size = 2048


class Embedder3072(TestEmbedder):
    vector_size = 3072


PATH = f"{TestEmbedder.__module__}.{TestEmbedder.__name__}"
ALTERNATE_PATH = f"{__name__}.AlternateEmbedder"
PATH_768 = f"{__name__}.Embedder768"
PATH_1536 = f"{__name__}.Embedder1536"
PATH_2048 = f"{__name__}.Embedder2048"
PATH_3072 = f"{__name__}.Embedder3072"


def fingerprint(path: str) -> str:
    configuration = embedding_configuration(get_component_by_name(path)())
    assert configuration
    return configuration

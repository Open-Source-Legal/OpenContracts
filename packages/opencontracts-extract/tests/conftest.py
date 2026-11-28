from __future__ import annotations

import sys
from pathlib import Path

import pytest
from pydantic_ai import models

TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS_DIR))

from fake_opencontracts import SCHEMA_PATH, FakeOpenContracts  # noqa: E402

from oc_extract.index import DocumentIndex  # noqa: E402
from oc_extract.models import Annotation, Document  # noqa: E402
from oc_extract.sources.bundle import Bundle, BundleSource  # noqa: E402

BUNDLE_PATH = TESTS_DIR / "fixtures" / "nda_bundle.json"

requires_golden_schema = pytest.mark.skipif(
    not SCHEMA_PATH.exists(),
    reason=f"golden SDL not found at {SCHEMA_PATH} (set OC_GRAPHQL_SCHEMA)",
)


@pytest.fixture
def bundle() -> Bundle:
    return Bundle.model_validate_json(BUNDLE_PATH.read_text(encoding="utf-8"))


@pytest.fixture
def bundle_source() -> BundleSource:
    return BundleSource.from_path(BUNDLE_PATH)


@pytest.fixture
def fake_server(bundle: Bundle) -> FakeOpenContracts:
    if not SCHEMA_PATH.exists():
        pytest.skip(f"golden SDL not found at {SCHEMA_PATH}")
    return FakeOpenContracts(bundle)


@pytest.fixture
def nda_document(bundle: Bundle) -> Document:
    stored = bundle.documents[0]
    return Document(id=stored.id, title=stored.title, file_type=stored.file_type)


@pytest.fixture
def nda_index(bundle: Bundle, nda_document: Document) -> DocumentIndex:
    """The Acme/Globex NDA as the corpus ``corpus-ndas`` sees it."""
    stored = bundle.documents[0]
    annotations = [
        Annotation.model_validate(a.model_dump(exclude={"corpus_id"}))
        for a in stored.annotations
        if a.corpus_id in (None, "corpus-ndas")
    ]
    return DocumentIndex(nda_document, annotations, stored.text or "")


@pytest.fixture(autouse=True)
def _no_real_model_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    """A test that reaches a real provider is a bug: fail loudly instead.

    Scoped per test (and restored afterwards) rather than set at import time,
    so the guard never leaks into another suite sharing the process — e.g.
    the server's, whose cassette-replayed model calls it would block.
    """
    monkeypatch.setattr(models, "ALLOW_MODEL_REQUESTS", False)

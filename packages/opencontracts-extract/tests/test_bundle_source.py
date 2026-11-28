from __future__ import annotations

import json

import pytest

from oc_extract.sources import (
    BundleSource,
    DocumentSelection,
    NotFoundError,
    SourceError,
)
from oc_extract.sources.base import DocumentSource


async def test_fieldset_and_corpus_documents(bundle_source):
    fieldset = await bundle_source.get_fieldset("fs-nda")
    assert [c.name for c in fieldset.columns][:3] == [
        "Parties",
        "Effective Date",
        "Governing Law",
    ]
    documents = await bundle_source.list_documents(
        DocumentSelection(corpus_id="corpus-ndas")
    )
    assert [d.id for d in documents] == ["doc-acme-globex", "doc-initech"]
    assert (
        await bundle_source.list_documents(DocumentSelection(corpus_id="elsewhere"))
        == []
    )


async def test_annotations_are_scoped_to_the_corpus(bundle_source):
    [document] = await bundle_source.list_documents(
        DocumentSelection(document_ids=("doc-acme-globex",))
    )
    in_corpus = {
        a.id for a in await bundle_source.get_annotations(document, "corpus-ndas")
    }
    no_corpus = {a.id for a in await bundle_source.get_annotations(document, None)}
    assert "a-gl-clause" in in_corpus and "a-other-corpus" not in in_corpus
    assert "a-gl-clause" not in no_corpus and "a-s3-1" in no_corpus


async def test_extract_target(bundle_source):
    target = await bundle_source.get_extract("ex-1")
    assert (target.fieldset_id, target.corpus_id) == ("fs-nda", "corpus-ndas")
    assert [d.id for d in target.documents] == ["doc-acme-globex"]


async def test_missing_objects_raise_not_found(bundle_source):
    for call in (
        bundle_source.get_fieldset("nope"),
        bundle_source.get_extract("nope"),
        bundle_source.list_documents(DocumentSelection(document_ids=("nope",))),
    ):
        with pytest.raises(NotFoundError):
            await call
    with pytest.raises(NotImplementedError):
        await bundle_source.semantic_search(None, "q", corpus_id=None, limit=1)


async def test_text_path_is_relative_to_the_bundle(tmp_path):
    (tmp_path / "texts").mkdir()
    (tmp_path / "texts" / "d.txt").write_text("Clause text", encoding="utf-8")
    path = tmp_path / "bundle.json"
    path.write_text(
        json.dumps(
            {"documents": [{"id": "d", "text_path": "texts/d.txt"}, {"id": "e"}]}
        ),
        encoding="utf-8",
    )
    source = BundleSource.from_path(path)
    [d, e] = await source.list_documents(DocumentSelection(document_ids=("d", "e")))
    assert await source.get_document_text(d) == "Clause text"
    assert await source.get_document_text(e) == ""


async def test_unreadable_bundles_and_text_raise_source_errors(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text('{"documents": [{"id": 1, "unexpected": true}]}', encoding="utf-8")
    with pytest.raises(SourceError, match="Cannot load bundle"):
        BundleSource.from_path(bad)
    with pytest.raises(SourceError):
        BundleSource.from_path(tmp_path / "missing.json")
    path = tmp_path / "bundle.json"
    path.write_text(json.dumps({"documents": [{"id": "d", "text_path": "gone.txt"}]}))
    source = BundleSource.from_path(path)
    [d] = await source.list_documents(DocumentSelection(document_ids=("d",)))
    with pytest.raises(SourceError, match="gone.txt"):
        await source.get_document_text(d)


def test_selection_requires_a_target():
    with pytest.raises(ValueError):
        DocumentSelection()


async def test_sources_are_async_context_managers(bundle_source):
    async with bundle_source as entered:
        assert isinstance(entered, DocumentSource)

""":class:`DocumentSource` that reads a static JSON bundle.

For offline and reproducible runs (and tests): the same fieldsets, documents
and annotation hierarchies an OpenContracts API would serve, in one file::

    {
      "fieldsets": [{"id": "fs-1", "name": "NDA terms", "columns": [...]}],
      "documents": [{
        "id": "doc-1", "title": "Mutual NDA", "file_type": "text/plain",
        "text": "...",            # or "text_path": "doc-1.txt" (relative)
        "corpus_ids": ["corpus-1"],
        "annotations": [{"id": "a1", "raw_text": "...", "structural": true,
                         "parent_id": null, "label": "Section"}]
      }],
      "extracts": [{"id": "ex-1", "name": "...", "fieldset_id": "fs-1",
                    "corpus_id": "corpus-1", "document_ids": ["doc-1"]}]
    }

Column and annotation keys are the snake_case fields of
:class:`~oc_extract.models.Column` / :class:`~oc_extract.models.Annotation`.
An annotation may carry ``corpus_id`` to scope it to one corpus, like
non-structural annotations on the server.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from oc_extract.models import Annotation, Column, Document, ExtractTarget, Fieldset
from oc_extract.sources.base import (
    DocumentSelection,
    DocumentSource,
    NotFoundError,
    SourceError,
)


class BundleAnnotation(Annotation):
    corpus_id: str | None = None


class BundleDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    title: str | None = None
    file_type: str | None = None
    page_count: int | None = None
    text: str | None = None
    text_path: str | None = None
    corpus_ids: list[str] = Field(default_factory=list)
    annotations: list[BundleAnnotation] = Field(default_factory=list)


class BundleFieldset(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    description: str = ""
    columns: list[Column] = Field(default_factory=list)


class BundleExtract(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    name: str = ""
    fieldset_id: str
    corpus_id: str | None = None
    document_ids: list[str] = Field(default_factory=list)


class Bundle(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fieldsets: list[BundleFieldset] = Field(default_factory=list)
    documents: list[BundleDocument] = Field(default_factory=list)
    extracts: list[BundleExtract] = Field(default_factory=list)


class BundleSource(DocumentSource):
    """Serve a :class:`Bundle` from memory."""

    def __init__(self, bundle: Bundle, *, base_dir: Path | None = None) -> None:
        self._bundle = bundle
        self._base_dir = base_dir or Path.cwd()
        self._fieldsets = {f.id: f for f in bundle.fieldsets}
        self._documents = {d.id: d for d in bundle.documents}
        self._extracts = {e.id: e for e in bundle.extracts}

    @classmethod
    def from_path(cls, path: str | Path) -> BundleSource:
        path = Path(path)
        try:
            raw: Any = json.loads(path.read_text(encoding="utf-8"))
            bundle = Bundle.model_validate(raw)
        except (OSError, ValueError, ValidationError) as exc:
            raise SourceError(f"Cannot load bundle {path}: {exc}") from exc
        return cls(bundle, base_dir=path.parent)

    def _require_document(self, document_id: str) -> BundleDocument:
        try:
            return self._documents[document_id]
        except KeyError:
            raise NotFoundError(f"Document {document_id} not found") from None

    @staticmethod
    def _public(document: BundleDocument) -> Document:
        return Document(
            id=document.id,
            title=document.title,
            file_type=document.file_type,
            page_count=document.page_count,
        )

    async def get_fieldset(self, fieldset_id: str) -> Fieldset:
        try:
            fieldset = self._fieldsets[fieldset_id]
        except KeyError:
            raise NotFoundError(f"Fieldset {fieldset_id} not found") from None
        return Fieldset(
            id=fieldset.id,
            name=fieldset.name,
            description=fieldset.description,
            columns=tuple(fieldset.columns),
        )

    async def get_extract(self, extract_id: str) -> ExtractTarget:
        try:
            extract = self._extracts[extract_id]
        except KeyError:
            raise NotFoundError(f"Extract {extract_id} not found") from None
        return ExtractTarget(
            id=extract.id,
            name=extract.name,
            fieldset_id=extract.fieldset_id,
            corpus_id=extract.corpus_id,
            documents=tuple(
                self._public(self._require_document(i)) for i in extract.document_ids
            ),
        )

    async def list_documents(self, selection: DocumentSelection) -> list[Document]:
        if selection.document_ids:
            return [
                self._public(self._require_document(i)) for i in selection.document_ids
            ]
        return [
            self._public(d)
            for d in self._bundle.documents
            if selection.corpus_id in d.corpus_ids
        ]

    async def get_document_text(self, document: Document) -> str:
        stored = self._require_document(document.id)
        if stored.text is not None:
            return stored.text
        if stored.text_path:
            try:
                return (self._base_dir / stored.text_path).read_text(
                    encoding="utf-8", errors="replace"
                )
            except OSError as exc:
                raise SourceError(f"Cannot read {stored.text_path}: {exc}") from exc
        return ""

    async def get_annotations(
        self, document: Document, corpus_id: str | None
    ) -> list[Annotation]:
        stored = self._require_document(document.id)
        return [
            Annotation.model_validate(a.model_dump(exclude={"corpus_id"}))
            for a in stored.annotations
            if a.corpus_id is None or a.corpus_id == corpus_id
        ]

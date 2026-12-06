"""Run an in-tree pipeline component on Doc Chipper.

Doc Chipper (``docs/pipelines/doc_chipper.md``) owns the parse: document bytes
in, ``OpenContractDocExport`` out. An adapter keeps what belongs to
OpenContracts: the class path its settings are stored under, the ``Settings``
schema an administrator edits, reading the document from storage, and the
error type ``ingest_doc`` retries on.
"""

from __future__ import annotations

import dataclasses
from abc import ABC, abstractmethod
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, cast

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from doc_chipper.core.document import DocumentInput
from doc_chipper.core.exceptions import DocChipperError
from doc_chipper.core.parser import BaseParser as ChipperBaseParser
from doc_chipper.utils.image_store import set_image_store
from doc_chipper.utils.pdf_token_extraction import configure_image_limits

from opencontractserver.documents.models import Document
from opencontractserver.pipeline.base.exceptions import DocumentParsingError
from opencontractserver.pipeline.base.parser import BaseParser
from opencontractserver.types.dicts import OpenContractDocExport


class StorageImageStore:
    """Where Doc Chipper puts extracted images: Django's default storage.

    Without a registered store Doc Chipper inlines every image as base64 in
    its PAWLs token, which would grow the stored PAWLs file by the size of
    the document's images.
    """

    def save(self, path: str, data: bytes) -> str | None:
        """Store ``data`` and return the name it was saved under, which
        differs from ``path`` when that name was taken."""
        return default_storage.save(path, ContentFile(data))

    def load(self, path: str) -> bytes | None:
        with default_storage.open(path, "rb") as image:
            return image.read()


def configure_doc_chipper() -> None:
    """Give Doc Chipper this deployment's image storage and image limits.

    Doc Chipper would otherwise read the limits from its own ``DOC_CHIPPER_*``
    environment variables. Called from ``DocumentsConfig.ready``.
    """
    set_image_store(StorageImageStore())
    configure_image_limits(
        max_image_size_bytes=settings.MAX_IMAGE_SIZE_BYTES,
        max_total_images_size_bytes=settings.MAX_TOTAL_IMAGES_SIZE_BYTES,
        gc_interval_pages=settings.IMAGE_EXTRACTION_GC_INTERVAL_PAGES,
    )


@contextmanager
def doc_chipper_errors() -> Iterator[None]:
    """Re-raise a Doc Chipper error as the one ``ingest_doc`` classifies.

    ``ingest_doc`` fails a document at once on a permanent
    ``DocumentParsingError`` and retries a transient one. It treats any other
    exception as transient, so an untranslated permanent failure would be
    retried.
    """
    try:
        yield
    except DocChipperError as error:
        raise DocumentParsingError(
            str(error), is_transient=error.is_transient
        ) from error


def document_input(
    document: Document, data: bytes, *, filename: str, mime_type: str
) -> DocumentInput:
    """Describe ``document`` to Doc Chipper.

    ``title`` names the upload sent to Docxodus and Warp-Ingest;
    ``document_id`` names Docling's chunk uploads and labels log lines.
    """
    return DocumentInput(
        data=data,
        filename=filename,
        mime_type=mime_type,
        title=document.title or "",
        description=document.description or "",
        document_id=str(document.pk),
    )


class DocChipperParser(BaseParser, ABC):
    """A parser whose parse is done by :attr:`chipper_class`.

    A subclass names its Doc Chipper parser with ``chipper_class = ...``.
    Until one does, the class is abstract, so the registry does not offer an
    intermediate base as a parser.
    """

    @property
    @abstractmethod
    def chipper_class(self) -> type[ChipperBaseParser]:
        """The Doc Chipper parser this adapter runs."""

    def doc_chipper_component(self) -> ChipperBaseParser:
        """The Doc Chipper parser, configured from this parser's settings.

        ``environ={}`` stops Doc Chipper reading the process environment:
        a value comes from ``PipelineSettings`` (or the explicit
        ``component_settings`` snapshot), else from the schema's default.
        """
        settings = (
            dataclasses.asdict(self.settings) if self.settings is not None else {}
        )
        # A setting OpenContracts alone uses (``max_chord_tasks``) stays here.
        chipper_schema = getattr(self.chipper_class, "Settings", None)
        if dataclasses.is_dataclass(chipper_schema):
            known = {field.name for field in dataclasses.fields(chipper_schema)}
            settings = {k: v for k, v in settings.items() if k in known}
        return self.chipper_class(component_settings=settings, environ={})

    def parse_with_doc_chipper(
        self, document: DocumentInput, **all_kwargs: Any
    ) -> OpenContractDocExport:
        """Parse ``document`` with the kwargs ``parse_document`` merged.

        Doc Chipper lets call kwargs win over its component settings. The
        kwargs here already carry OpenContracts' order, in which stored
        settings win (issue #2115), so that order is the one that applies.
        """
        with doc_chipper_errors():
            export = self.doc_chipper_component().parse_document(document, **all_kwargs)
        return cast(OpenContractDocExport, export)

    def parse_bytes_with_doc_chipper(
        self,
        data: bytes,
        *,
        mime_type: str,
        title: str = "",
        doc_id: int = 0,
        **all_kwargs: Any,
    ) -> OpenContractDocExport:
        """Parse source bytes that come without a ``Document`` row.

        This is the database-free entry point: ``_parse_document_impl`` calls
        it after reading storage, and the remote ingest worker calls it with
        bytes it read itself.
        """
        return self.parse_with_doc_chipper(
            DocumentInput(
                data=data,
                filename=title or f"doc_{doc_id}",
                mime_type=mime_type,
                title=title,
                document_id=str(doc_id),
            ),
            **all_kwargs,
        )

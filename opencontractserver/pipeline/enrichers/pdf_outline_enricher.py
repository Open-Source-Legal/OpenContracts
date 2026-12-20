"""Enricher that turns a PDF's embedded /Outlines bookmarks into OC_SECTION
annotations — a navigable in-document table of contents.

Most published PDFs (budget documents, statutes, reports) ship an embedded
outline (``/Outlines`` — the bookmark tree). ``pypdf`` exposes it via
``reader.outline``: a deterministic, hierarchical table of contents. This
enricher walks that tree and emits one ``OC_SECTION`` token annotation per
bookmark, anchored to the real PAWLs tokens of the heading on the bookmark's
destination page, with the outline nesting preserved via ``parent_id``.

The PAWLs token data is already present in the parser's ``OpenContractDocExport``
(``pawls_file_content``) by the time enrichers run, so no re-tokenisation is
needed. A bookmark whose title cannot be located among the tokens of its
destination page (image-only heading, or a bookmark label that differs from the
printed heading) is dropped, and its children are re-parented to the nearest
matched ancestor so the surviving tree stays connected.

A document with no usable outline is returned unchanged.

The outline walk and the token anchoring are Doc Chipper's
(``doc_chipper.enrichers.pdf_outline_enricher``). This class keeps the
settings schema and reads the PDF from storage.
"""

import logging
from dataclasses import dataclass, field
from typing import Any, ClassVar, cast

from django.core.files.storage import default_storage
from doc_chipper.enrichers.pdf_outline_enricher import (
    PdfOutlineEnricher as ChipperPdfOutlineEnricher,
)

from opencontractserver.constants.annotations import (
    PDF_OUTLINE_FUZZY_MATCH_THRESHOLD,
    PDF_OUTLINE_MAX_DEPTH,
    PDF_OUTLINE_MAX_ENTRIES,
)
from opencontractserver.constants.document_processing import PDF_MIME_TYPE
from opencontractserver.documents.models import Document
from opencontractserver.pipeline.base.doc_chipper import (
    DocChipperAdapter,
    document_input,
)
from opencontractserver.pipeline.base.enricher import BaseEnricher
from opencontractserver.pipeline.base.file_types import FileTypeEnum
from opencontractserver.pipeline.base.settings_schema import (
    PipelineSetting,
    SettingType,
)
from opencontractserver.types.dicts import OpenContractDocExport

logger = logging.getLogger(__name__)


class PdfOutlineEnricher(DocChipperAdapter[ChipperPdfOutlineEnricher], BaseEnricher):
    """Emit OC_SECTION annotations from a PDF's embedded bookmark outline."""

    title: str = "PDF Outline Enricher"
    description: str = (
        "Reads a PDF's embedded /Outlines bookmarks and appends hierarchical "
        "OC_SECTION token annotations, forming a navigable in-document table "
        "of contents."
    )
    author: str = "OpenContracts"
    dependencies: ClassVar[list[str]] = ["pypdf>=6.11.0,<7"]
    supported_file_types: ClassVar[list[FileTypeEnum]] = [FileTypeEnum.PDF]
    chipper_class = ChipperPdfOutlineEnricher

    @dataclass
    class Settings:
        """Configuration schema for PdfOutlineEnricher."""

        fuzzy_match_threshold: float = field(
            default=PDF_OUTLINE_FUZZY_MATCH_THRESHOLD,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description=(
                        "Minimum similarity (0.0-1.0) for fuzzy-matching a "
                        "bookmark title to text on its destination page. "
                        "Bookmarks below this are dropped."
                    ),
                )
            },
        )
        max_entries: int = field(
            default=PDF_OUTLINE_MAX_ENTRIES,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description=(
                        "Maximum number of OC_SECTION annotations emitted "
                        "for a single document."
                    ),
                )
            },
        )
        max_depth: int = field(
            default=PDF_OUTLINE_MAX_DEPTH,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description=(
                        "Maximum /Outlines nesting depth walked; deeper "
                        "branches are pruned."
                    ),
                )
            },
        )

    def _enrich_document_impl(
        self,
        user_id: int,
        doc_id: int,
        export_data: OpenContractDocExport,
        **all_kwargs,
    ) -> OpenContractDocExport:
        """Append OC_SECTION annotations derived from the PDF's outline.

        Returns ``export_data`` unchanged if the document has no PDF, the PDF
        has no usable outline, or the export carries no PAWLs token data.
        Enrichment is strictly additive. An unexpected error propagates to
        ``run_enrichers``, which isolates the failure so a misbehaving
        enricher never fails document ingestion.
        """
        document = Document.objects.get(pk=doc_id)
        pdf_name = document.pdf_file.name if document.pdf_file else None
        if not pdf_name:
            logger.info("PdfOutlineEnricher: doc %s has no pdf_file; skipping.", doc_id)
            return export_data

        with default_storage.open(pdf_name, "rb") as pdf_file:
            pdf_bytes = pdf_file.read()

        enriched = self.doc_chipper_component().enrich_document(
            document_input(
                document, pdf_bytes, filename=pdf_name, mime_type=PDF_MIME_TYPE
            ),
            cast(Any, export_data),
            **all_kwargs,
        )
        return cast(OpenContractDocExport, enriched)

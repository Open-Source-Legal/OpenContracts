"""Warp-Ingest PDF parser (REST client).

Delegates PDF parsing to a `Warp-Ingest <https://github.com/Open-Source-Legal/Warp-Ingest>`_
microservice via its REST API. Warp-Ingest is a deterministic, rule-based PDF
parser (pdfplumber word boxes + font/graphics heuristics, optional RapidOCR for
scanned pages) that renders directly to the OpenContracts structural export
format — PAWLS word tokens, per-block structural annotations, and a heading
hierarchy expressed as ``parent_id`` links + explicit relationships.

This mirrors the :class:`~opencontractserver.pipeline.parsers.docling_parser_rest.DoclingParser`
pattern: the heavy parsing dependencies live in an isolated container (run the
official ``ghcr.io/open-source-legal/warp-ingest`` image, see
``docs/pipelines/warp_ingest_parser.md``) and OpenContracts talks to it over
HTTP, so the Django image stays slim.

Unlike Docling, Warp-Ingest is **not** chunked here: it is CPU-only (no per-page
GPU layout model) and its native API accepts a whole PDF, and it performs
cross-page structure joining (heading hierarchies, tables and lists that span
page boundaries) that page-range chunking would fragment. The whole document is
sent in a single request, matching :class:`DocxodusServiceParser`'s non-chunked
REST shape.
"""

import logging
from dataclasses import dataclass, field
from typing import Optional

from django.core.files.storage import default_storage
from doc_chipper.constants import BYTES_PER_MEGABYTE
from doc_chipper.parsers.warp_ingest_parser import (
    WarpIngestParser as ChipperWarpIngestParser,
)

from opencontractserver.constants.document_processing import (
    PDF_MIME_TYPE,
    WARP_INGEST_DEFAULT_MAX_FILE_SIZE_MB,
    WARP_INGEST_PARSER_REQUEST_TIMEOUT_SECONDS,
)
from opencontractserver.pipeline.base.doc_chipper import DocChipperParser
from opencontractserver.pipeline.base.exceptions import DocumentParsingError
from opencontractserver.pipeline.base.file_types import FileTypeEnum
from opencontractserver.pipeline.base.settings_schema import (
    PipelineSetting,
    SettingType,
)
from opencontractserver.types.dicts import OpenContractDocExport

logger = logging.getLogger(__name__)


def read_pdf_within_limit(doc_id: int, max_file_size_mb: int) -> tuple[bytes, str]:
    """Read a document's PDF from storage, refusing one over the size limit.

    Warp-Ingest takes the whole PDF at once (this parser does not chunk), so
    the size is checked against storage metadata *before* the bytes are read:
    an over-limit file is never buffered at all. Fails permanently (no retry).

    Returns:
        The PDF bytes and the document title.
    """
    from opencontractserver.documents.models import Document

    document = Document.objects.get(pk=doc_id)

    # ``pdf_file`` is the generic storage field for every uploaded document
    # (the name is historical, not format-specific).
    if not document.pdf_file.name:
        raise DocumentParsingError(
            f"Document {doc_id} has no PDF file associated",
            is_transient=False,
        )

    file_size_mb = default_storage.size(document.pdf_file.name) / BYTES_PER_MEGABYTE
    if file_size_mb > max_file_size_mb:
        raise DocumentParsingError(
            f"PDF for document {doc_id} is {file_size_mb:.1f} MB, exceeding "
            f"the {max_file_size_mb} MB Warp-Ingest limit. Adjust "
            f"WARP_INGEST_MAX_FILE_SIZE_MB to raise it.",
            is_transient=False,
        )

    with default_storage.open(document.pdf_file.name, "rb") as f:
        return f.read(), document.title or ""


class WarpIngestParser(DocChipperParser):
    """Parse PDFs via a Warp-Ingest microservice and return an OpenContractDocExport.

    Settings are loaded from the ``PipelineSettings`` database singleton (seeded
    from environment via the ``migrate_pipeline_settings`` management command);
    the dataclass defaults are the runtime fallback when nothing is stored.
    """

    title = "Warp-Ingest Parser (REST)"
    description = (
        "Parses PDF documents using a Warp-Ingest microservice — a deterministic, "
        "rule-based parser that renders directly to the OpenContracts format."
    )
    author = "OpenContracts Team"
    dependencies = ["requests"]
    supported_file_types = [FileTypeEnum.PDF]

    @dataclass
    class Settings:
        """Configuration schema for WarpIngestParser."""

        service_url: str = field(
            default="http://warp-ingest:5001/api/parse",
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.REQUIRED,
                    required=True,
                    description="URL of the Warp-Ingest /api/parse endpoint",
                    env_var="WARP_INGEST_PARSER_SERVICE_URL",
                )
            },
        )
        api_key: str = field(
            default="",
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.SECRET,
                    description=(
                        "API key sent in the X-API-Key header; must match the "
                        "Warp-Ingest service's WARP_API_KEY (which itself defaults "
                        "to 'abc123'). Warp-Ingest always requires a key, so a "
                        "blank value here yields a 401 from the service."
                    ),
                    env_var="WARP_INGEST_API_KEY",
                )
            },
        )
        request_timeout: int = field(
            default=WARP_INGEST_PARSER_REQUEST_TIMEOUT_SECONDS,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Request timeout in seconds",
                    env_var="WARP_INGEST_PARSER_TIMEOUT",
                )
            },
        )
        use_cloud_run_iam_auth: bool = field(
            default=False,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Force Google Cloud Run IAM authentication",
                    env_var="WARP_INGEST_USE_CLOUD_RUN_IAM_AUTH",
                )
            },
        )
        apply_ocr: bool = field(
            default=False,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description=(
                        "Force OCR on every page. Leave False to let Warp-Ingest "
                        "auto-detect pages that lack an embedded text layer."
                    ),
                    env_var="WARP_INGEST_APPLY_OCR",
                )
            },
        )
        disable_ocr: bool = field(
            default=False,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Disable OCR entirely (mutually exclusive with apply_ocr)",
                    env_var="WARP_INGEST_DISABLE_OCR",
                )
            },
        )
        semantic_units: bool = field(
            default=False,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Append Warp-Ingest's Semantic-Unit clause annotation layer",
                    env_var="WARP_INGEST_SEMANTIC_UNITS",
                )
            },
        )
        include_images: bool = field(
            default=False,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description=(
                        "Embed extracted images in the export for multimodal "
                        "processing (increases payload size)."
                    ),
                    env_var="WARP_INGEST_INCLUDE_IMAGES",
                )
            },
        )
        max_file_size_mb: int = field(
            default=WARP_INGEST_DEFAULT_MAX_FILE_SIZE_MB,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description=(
                        "Maximum PDF size in MB. The whole file is buffered in "
                        "memory and POSTed in one request (this parser does not "
                        "chunk), so this caps a worker's peak memory per parse."
                    ),
                    env_var="WARP_INGEST_MAX_FILE_SIZE_MB",
                )
            },
        )

    chipper_class = ChipperWarpIngestParser

    def _parse_document_impl(
        self, user_id: int, doc_id: int, **all_kwargs
    ) -> Optional[OpenContractDocExport]:
        """Read the PDF from storage and send it to the Warp-Ingest service.

        Args:
            user_id: The ID of the user parsing the document.
            doc_id: The ID of the target Document in the database.
            **all_kwargs: Effective settings + call-time overrides
                (``apply_ocr``, ``disable_ocr``, ``semantic_units``,
                ``include_images``).
        """
        settings = self.settings if self.settings is not None else self.Settings()
        pdf_bytes, title = read_pdf_within_limit(doc_id, settings.max_file_size_mb)

        return self.parse_pdf_bytes(pdf_bytes, title=title, doc_id=doc_id, **all_kwargs)

    def parse_pdf_bytes(
        self, pdf_bytes: bytes, *, title: str = "", doc_id: int = 0, **all_kwargs
    ) -> OpenContractDocExport:
        """Parse raw PDF bytes without reading a Document or storage fields."""
        return self.parse_bytes_with_doc_chipper(
            pdf_bytes, mime_type=PDF_MIME_TYPE, title=title, doc_id=doc_id, **all_kwargs
        )

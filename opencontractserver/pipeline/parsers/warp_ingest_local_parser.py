"""Warp-Ingest PDF parser, run in this process.

The same engine as
:class:`~opencontractserver.pipeline.parsers.warp_ingest_parser.WarpIngestParser`,
without the microservice: ``warp-ingest`` is pure Python (pdfplumber + rule-based
layout), so the lite run profile imports it directly instead of POSTing the PDF
to a sidecar container. Output is identical for the same ``warp-ingest`` release.

``warp-ingest`` is an optional dependency (``requirements/lite.txt``) and needs
NLTK's ``stopwords`` and ``punkt`` data. It is imported on first parse, so this
module loads (and the component is listed) without it.
"""

from __future__ import annotations

import logging
import os
import tempfile
from dataclasses import dataclass, field

from opencontractserver.constants.document_processing import (
    WARP_INGEST_DEFAULT_MAX_FILE_SIZE_MB,
)
from opencontractserver.pipeline.base.exceptions import DocumentParsingError
from opencontractserver.pipeline.base.file_types import FileTypeEnum
from opencontractserver.pipeline.base.parser import BaseParser
from opencontractserver.pipeline.base.settings_schema import (
    PipelineSetting,
    SettingType,
)
from opencontractserver.pipeline.parsers.warp_ingest_parser import (
    read_pdf_within_limit,
)
from opencontractserver.types.dicts import OpenContractDocExport

logger = logging.getLogger(__name__)

# The render format that makes Warp-Ingest emit an OpenContractDocExport.
_RENDER_FORMAT = "opencontracts"
_EXPORT_KEYS = ("content", "pawls_file_content", "labelled_text")


class WarpIngestLocalParser(BaseParser):
    """Parse PDFs with the Warp-Ingest library in-process (no microservice)."""

    title = "Warp-Ingest Parser (in-process)"
    description = (
        "Parses PDF documents with the Warp-Ingest library inside the server "
        "process — deterministic, rule-based, CPU-only, no sidecar container."
    )
    author = "OpenContracts Team"
    dependencies = ["warp-ingest"]
    supported_file_types = [FileTypeEnum.PDF]

    @dataclass
    class Settings:
        """Configuration schema for WarpIngestLocalParser."""

        apply_ocr: bool = field(
            default=False,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description=(
                        "Force OCR on every page (needs the warp-ingest[ocr] "
                        "extra). Leave False to let Warp-Ingest auto-detect "
                        "pages that lack an embedded text layer."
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
        max_file_size_mb: int = field(
            default=WARP_INGEST_DEFAULT_MAX_FILE_SIZE_MB,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description=(
                        "Maximum PDF size in MB. The whole file is parsed in "
                        "memory, so this caps the process's peak memory per parse."
                    ),
                    env_var="WARP_INGEST_MAX_FILE_SIZE_MB",
                )
            },
        )

    def _parse_document_impl(
        self, user_id: int, doc_id: int, **all_kwargs
    ) -> OpenContractDocExport | None:
        settings = self.settings if self.settings is not None else self.Settings()
        pdf_bytes, _title = read_pdf_within_limit(doc_id, settings.max_file_size_mb)
        return self.parse_pdf_bytes(pdf_bytes, doc_id=doc_id, **all_kwargs)

    def parse_pdf_bytes(
        self, pdf_bytes: bytes, *, doc_id: int = 0, **all_kwargs
    ) -> OpenContractDocExport:
        """Parse raw PDF bytes without reading a Document or storage fields."""
        settings = self.settings if self.settings is not None else self.Settings()
        apply_ocr = all_kwargs.get("apply_ocr", settings.apply_ocr)
        disable_ocr = all_kwargs.get("disable_ocr", settings.disable_ocr)
        if apply_ocr and disable_ocr:
            raise DocumentParsingError(
                f"WarpIngestLocalParser misconfigured for document {doc_id}: "
                "apply_ocr and disable_ocr are mutually exclusive.",
                is_transient=False,
            )

        try:
            from warp_ingest.ingestor.pdf_ingestor import PDFIngestor
        except Exception as exc:  # ImportError, or missing NLTK data at import
            raise DocumentParsingError(
                "The in-process Warp-Ingest parser needs the 'warp-ingest' "
                "package and NLTK's 'stopwords' and 'punkt' data "
                f"(requirements/lite.txt): {exc}",
                is_transient=False,
            ) from exc

        parse_options = {
            "parse_and_render_only": True,
            "render_format": _RENDER_FORMAT,
            "parse_pages": (),
            "apply_ocr": apply_ocr,
            "disable_ocr": disable_ocr,
            "semantic_units": all_kwargs.get("semantic_units", settings.semantic_units),
            "include_images": False,
        }

        # Warp-Ingest reads from a path.
        handle, pdf_path = tempfile.mkstemp(suffix=".pdf")
        try:
            with os.fdopen(handle, "wb") as pdf_file:
                pdf_file.write(pdf_bytes)
            export = PDFIngestor(pdf_path, parse_options).return_dict.get("result")
        except Exception as exc:
            # A deterministic parser fails the same way on a retry.
            raise DocumentParsingError(
                f"Warp-Ingest failed to parse document {doc_id}: {exc}",
                is_transient=False,
            ) from exc
        finally:
            if os.path.exists(pdf_path):
                os.unlink(pdf_path)

        if not isinstance(export, dict) or not any(k in export for k in _EXPORT_KEYS):
            raise DocumentParsingError(
                f"Warp-Ingest produced no OpenContracts export for document {doc_id}",
                is_transient=False,
            )

        logger.info(
            "Parsed document %s in-process with Warp-Ingest (%s pages, %s "
            "annotations, %s relationships)",
            doc_id,
            export.get("page_count"),
            len(export.get("labelled_text", [])),
            len(export.get("relationships", [])),
        )
        return export  # type: ignore[return-value]

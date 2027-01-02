"""
LlamaParse Parser for OpenContracts.

This parser uses the LlamaParse v2 API (from LlamaIndex) to parse PDF documents
and extract structural annotations with bounding boxes.

Token extraction is performed using pdfplumber to enable word-level highlighting
in the frontend. The token extraction and bbox intersection logic is based on
the Docsling microservice implementation.
"""

import logging
import os
from dataclasses import dataclass, field
from typing import Optional

from django.core.files.storage import default_storage
from doc_chipper.parsers.llamaparse_parser import (
    LlamaParseParser as ChipperLlamaParseParser,
)

from opencontractserver.documents.models import Document
from opencontractserver.pipeline.base.doc_chipper import (
    DocChipperParser,
    document_input,
)
from opencontractserver.pipeline.base.file_types import FileTypeEnum
from opencontractserver.pipeline.base.settings_schema import (
    PipelineSetting,
    SettingType,
)
from opencontractserver.types.dicts import OpenContractDocExport

logger = logging.getLogger(__name__)


class LlamaParseParser(DocChipperParser):
    """
    A parser that uses the LlamaParse API to parse PDF documents.

    LlamaParse provides advanced document parsing with layout extraction,
    returning bounding boxes for various document elements (titles, text,
    tables, figures, lists).

    Settings are loaded from PipelineSettings database. Use the management
    command `migrate_pipeline_settings` to seed initial values from environment.
    The LlamaParse call, token extraction and annotation building run in Doc
    Chipper (``doc_chipper.parsers.llamaparse_parser``).
    """

    title = "LlamaParse Parser"
    description = (
        "Parses PDF documents using the LlamaParse API with layout extraction."
    )
    author = "OpenContracts Team"
    dependencies = ["llama-cloud"]
    supported_file_types = [FileTypeEnum.PDF]

    @dataclass
    class Settings:
        """Configuration schema for LlamaParseParser."""

        api_key: str = field(
            default="",
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.SECRET,
                    required=True,
                    description="LlamaParse API key (from LlamaIndex Cloud)",
                    env_var="LLAMAPARSE_API_KEY",
                )
            },
        )
        result_type: str = field(
            default="json",
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Output format: json, markdown, or text",
                    env_var="LLAMAPARSE_RESULT_TYPE",
                )
            },
        )
        extract_layout: bool = field(
            default=True,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Extract layout information with bounding boxes",
                    env_var="LLAMAPARSE_EXTRACT_LAYOUT",
                )
            },
        )
        tier: str = field(
            default="cost_effective",
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="LlamaParse tier, which sets the price per page: "
                    "fast, cost_effective, agentic or agentic_plus",
                    env_var="LLAMAPARSE_TIER",
                )
            },
        )
        version: str = field(
            default="latest",
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Tier version: latest, or a release date such as "
                    "2026-07-24 to keep results reproducible",
                    env_var="LLAMAPARSE_VERSION",
                )
            },
        )
        language: str = field(
            default="en",
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Document language code (e.g., en, es, fr)",
                    env_var="LLAMAPARSE_LANGUAGE",
                )
            },
        )
        extract_images: bool = field(
            default=True,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Extract images from PDF for multimodal processing",
                    env_var="LLAMAPARSE_EXTRACT_IMAGES",
                )
            },
        )
        image_format: str = field(
            default="jpeg",
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Format for extracted images (jpeg, png, webp)",
                    env_var="LLAMAPARSE_IMAGE_FORMAT",
                )
            },
        )
        image_quality: int = field(
            default=85,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="JPEG quality for extracted images (1-100)",
                    env_var="LLAMAPARSE_IMAGE_QUALITY",
                )
            },
        )
        image_dpi: int = field(
            default=150,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="DPI for cropped images",
                    env_var="LLAMAPARSE_IMAGE_DPI",
                )
            },
        )
        min_image_width: int = field(
            default=50,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Minimum width for extracted images (pixels)",
                    env_var="LLAMAPARSE_MIN_IMAGE_WIDTH",
                )
            },
        )
        min_image_height: int = field(
            default=50,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Minimum height for extracted images (pixels)",
                    env_var="LLAMAPARSE_MIN_IMAGE_HEIGHT",
                )
            },
        )

    chipper_class = ChipperLlamaParseParser

    def _parse_document_impl(
        self, user_id: int, doc_id: int, **all_kwargs
    ) -> Optional[OpenContractDocExport]:
        """
        Read the document from storage and parse it with LlamaParse.

        Args:
            user_id: ID of the user requesting the parse.
            doc_id: ID of the document to parse.
            **all_kwargs: Settings and call-time overrides, including:
                - api_key: Override the API key
                - result_type: Override the result type
                - extract_layout: Override layout extraction setting
                - tier, version: LlamaParse tier and its version
                - language: Document language

        Returns:
            OpenContractDocExport with the parsed document data, or None if
            the document or its file is missing.
        """
        try:
            document = Document.objects.get(pk=doc_id)
        except Document.DoesNotExist:
            logger.error(f"Document {doc_id} not found")
            return None

        # pdf_file is the generic storage field for every uploaded document.
        if not (document.pdf_file and document.pdf_file.name):
            logger.error(f"No PDF file found for document {doc_id}")
            return None

        with default_storage.open(document.pdf_file.name, "rb") as doc_file:
            doc_bytes = doc_file.read()

        return self.parse_with_doc_chipper(
            document_input(
                document,
                doc_bytes,
                filename=os.path.basename(document.pdf_file.name),
                mime_type=document.file_type or "",
            ),
            **all_kwargs,
        )

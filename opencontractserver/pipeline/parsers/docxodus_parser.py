import logging
from dataclasses import dataclass, field
from typing import Optional

from django.core.files.storage import default_storage
from doc_chipper.parsers.docxodus_parser import (
    DocxodusServiceParser as ChipperDocxodusParser,
)

from opencontractserver.constants.document_processing import DOCX_MIME_TYPE
from opencontractserver.pipeline.base.doc_chipper import DocChipperParser
from opencontractserver.pipeline.base.file_types import FileTypeEnum
from opencontractserver.pipeline.base.settings_schema import (
    PipelineSetting,
    SettingType,
)
from opencontractserver.types.dicts import OpenContractDocExport

logger = logging.getLogger(__name__)


class DocxodusServiceParser(DocChipperParser):
    """
    Parser that delegates DOCX processing to a Docxodus microservice via REST API.

    The microservice wraps Docxodus's OpenContractExporter.Export(), which produces
    OpenContractDocExport-compatible JSON with structural annotations and character
    offsets. Since the frontend WASM renderer also uses the same Docxodus library,
    character offsets are guaranteed to align perfectly.
    """

    title = "Docxodus Parser (REST)"
    description = "Parses DOCX documents using Docxodus microservice API."
    author = "OpenContracts Team"
    dependencies = ["requests"]
    supported_file_types = [FileTypeEnum.DOCX]

    @dataclass
    class Settings:
        """Configuration schema for DocxodusServiceParser."""

        service_url: str = field(
            default="http://docxodus-parser:8080/parse",
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.REQUIRED,
                    required=True,
                    description="URL of the Docxodus parser microservice",
                    env_var="DOCXODUS_PARSER_SERVICE_URL",
                )
            },
        )
        request_timeout: int = field(
            default=120,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Request timeout in seconds",
                    env_var="DOCXODUS_PARSER_TIMEOUT",
                )
            },
        )
        use_cloud_run_iam_auth: bool = field(
            default=False,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Force Google Cloud Run IAM authentication",
                    env_var="DOCXODUS_USE_CLOUD_RUN_IAM_AUTH",
                )
            },
        )
        max_file_size_mb: int = field(
            default=50,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Maximum DOCX file size in MB before base64 encoding",
                    env_var="DOCXODUS_MAX_FILE_SIZE_MB",
                )
            },
        )

    chipper_class = ChipperDocxodusParser

    def _parse_document_impl(
        self, user_id: int, doc_id: int, **all_kwargs
    ) -> Optional[OpenContractDocExport]:
        """Read the DOCX from storage and send it to the Docxodus service."""
        from opencontractserver.documents.models import Document

        document = Document.objects.get(pk=doc_id)

        # pdf_file is the generic storage field for all uploaded documents
        # (PDF, DOCX, TXT, etc.) — the name is historical, not format-specific.
        if not document.pdf_file.name:
            logger.error(f"No DOCX file found for document {doc_id}")
            return None

        with default_storage.open(document.pdf_file.name, "rb") as f:
            docx_bytes = f.read()

        return self.parse_docx_bytes(
            docx_bytes, title=document.title or "", doc_id=doc_id
        )

    def parse_docx_bytes(
        self, docx_bytes: bytes, *, title: str = "", doc_id: int = 0
    ) -> OpenContractDocExport:
        """Parse raw DOCX bytes using the same service normalization as ingestion."""
        return self.parse_bytes_with_doc_chipper(
            docx_bytes, mime_type=DOCX_MIME_TYPE, title=title, doc_id=doc_id
        )

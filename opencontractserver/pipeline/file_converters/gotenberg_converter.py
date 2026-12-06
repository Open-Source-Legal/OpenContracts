"""
Gotenberg-powered file converter.

Delegates file-to-PDF conversion to a Gotenberg service
(https://github.com/gotenberg/gotenberg) via its LibreOffice route
(``POST /forms/libreoffice/convert``). Gotenberg runs LibreOffice inside its
own container, so OpenContracts gains conversion for the full LibreOffice
import-filter catalogue (legacy Office, OpenDocument, iWork, WordPerfect,
HTML, images, ...) without bundling LibreOffice into the Django image.

The request, the response checks and the retry classification are Doc
Chipper's (``doc_chipper.converters.gotenberg_converter``). This class keeps
the settings schema, and ``BaseFileConverter`` keeps which extensions are
converted and how a converted document is stored.
"""

from dataclasses import dataclass, field

from doc_chipper.converters.gotenberg_converter import (
    GOTENBERG_SUPPORTED_EXTENSIONS,
)
from doc_chipper.converters.gotenberg_converter import (
    GotenbergFileConverter as ChipperGotenbergFileConverter,
)

from opencontractserver.constants.document_processing import (
    DEFAULT_GOTENBERG_SERVICE_URL,
    GOTENBERG_CONVERTER_REQUEST_TIMEOUT_SECONDS,
)
from opencontractserver.pipeline.base.doc_chipper import (
    DocChipperAdapter,
    doc_chipper_errors,
)
from opencontractserver.pipeline.base.exceptions import FileConversionError
from opencontractserver.pipeline.base.file_converter import BaseFileConverter
from opencontractserver.pipeline.base.settings_schema import (
    PipelineSetting,
    SettingType,
)


class GotenbergFileConverter(
    DocChipperAdapter[ChipperGotenbergFileConverter], BaseFileConverter
):
    """
    Converts documents to PDF using a Gotenberg service's LibreOffice route.

    The source file is uploaded as multipart form data; Gotenberg picks the
    LibreOffice import filter from the filename extension and returns the
    converted PDF bytes in the response body.
    """

    title = "Gotenberg PDF Converter"
    description = (
        "Converts office, legacy word-processor, spreadsheet, presentation, "
        "web, and image formats to PDF using a Gotenberg service "
        "(LibreOffice route). Natively parsed formats (pdf, txt, docx, md) "
        "are never converted."
    )
    author = "OpenContracts Team"
    dependencies = ["requests"]
    # Every extension the LibreOffice route accepts, minus the formats parsed
    # natively. ``BaseFileConverter.get_enabled_extensions`` also subtracts
    # NATIVE_PIPELINE_EXTENSIONS as defense in depth.
    supported_extensions = GOTENBERG_SUPPORTED_EXTENSIONS
    chipper_class = ChipperGotenbergFileConverter

    @dataclass
    class Settings:
        """Configuration schema for GotenbergFileConverter."""

        service_url: str = field(
            default=DEFAULT_GOTENBERG_SERVICE_URL,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Base URL of the Gotenberg service",
                    env_var="GOTENBERG_SERVICE_URL",
                )
            },
        )
        request_timeout: int = field(
            default=GOTENBERG_CONVERTER_REQUEST_TIMEOUT_SECONDS,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Conversion request timeout in seconds",
                    env_var="GOTENBERG_CONVERTER_TIMEOUT",
                )
            },
        )
        convert_extensions: str = field(
            default="",
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description=(
                        "Comma-separated list of file extensions to convert "
                        "to PDF (e.g. 'doc, rtf, odt, ppt'). Empty means "
                        "every extension Gotenberg supports. Natively parsed "
                        "formats (pdf, txt, docx, md) are always excluded."
                    ),
                )
            },
        )

    def _convert_to_pdf_impl(
        self, file_bytes: bytes, filename: str, **all_kwargs
    ) -> bytes | None:
        """Convert ``file_bytes`` to PDF with Doc Chipper's Gotenberg client.

        Raises:
            FileConversionError: Transient for timeouts, connection errors and
                5xx / 408 / 429 responses; permanent for other 4xx responses
                or a body that is not a PDF.
        """
        with doc_chipper_errors(FileConversionError):
            return self.doc_chipper_component().convert_to_pdf(
                file_bytes, filename, **all_kwargs
            )

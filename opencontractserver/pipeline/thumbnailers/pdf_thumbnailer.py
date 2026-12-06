from dataclasses import dataclass, field

from doc_chipper.thumbnailers.pdf_thumbnailer import (
    PdfThumbnailGenerator as ChipperPdfThumbnailGenerator,
)

from opencontractserver.pipeline.base.doc_chipper import DocChipperThumbnailGenerator
from opencontractserver.pipeline.base.file_types import FileTypeEnum
from opencontractserver.pipeline.base.settings_schema import (
    PipelineSetting,
    SettingType,
)


class PdfThumbnailGenerator(DocChipperThumbnailGenerator):
    """
    A thumbnail generator that creates thumbnails from PDF files: the first
    page, rendered by Doc Chipper at the configured size.

    Settings are loaded from PipelineSettings database. Use the management
    command `migrate_pipeline_settings` to seed initial values from environment.
    """

    title = "PDF Thumbnail Generator"
    description = "Generates a thumbnail image from PDF content."
    author = "JSv4"
    dependencies = []
    supported_file_types = [FileTypeEnum.PDF]
    chipper_class = ChipperPdfThumbnailGenerator

    @dataclass
    class Settings:
        """Configuration schema for PdfThumbnailGenerator."""

        height: int = field(
            default=300,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Height of generated thumbnail in pixels",
                )
            },
        )
        width: int = field(
            default=300,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Width of generated thumbnail in pixels",
                )
            },
        )

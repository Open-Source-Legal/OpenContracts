from dataclasses import dataclass, field

from doc_chipper.parsers.docling_parser_rest import (
    DoclingParser as ChipperDoclingParser,
)

from opencontractserver.constants import (
    DEFAULT_CHUNK_OVERLAP,
    DEFAULT_MAX_CHORD_TASKS,
    DEFAULT_MAX_CONCURRENT_CHUNKS,
    DEFAULT_MAX_PAGES_PER_CHUNK,
    DEFAULT_MIN_PAGES_FOR_CHUNKING,
)
from opencontractserver.constants.document_processing import (
    DOCLING_PARSER_REQUEST_TIMEOUT_SECONDS,
)
from opencontractserver.pipeline.base.chunked_parser import BaseChunkedParser
from opencontractserver.pipeline.base.file_types import FileTypeEnum
from opencontractserver.pipeline.base.settings_schema import (
    PipelineSetting,
    SettingType,
)


class DoclingParser(BaseChunkedParser):
    """
    A parser that delegates PDF document parsing to a Docling microservice via REST API
    instead of running the processing locally. This helps isolate complex dependencies
    and improves performance by offloading processing to a dedicated container.

    For large documents (above ``min_pages_for_chunking`` pages), the PDF is
    automatically split into page-range chunks that are parsed independently
    and reassembled.  Image extraction runs once on the full PDF after
    reassembly.

    The REST client, chunk reassembly and image extraction run in Doc Chipper
    (``doc_chipper.parsers.docling_parser_rest``); where the chunks run is
    decided by :class:`BaseChunkedParser`.
    """

    title = "Docling Parser (REST)"
    description = "Parses PDF documents using Docling microservice API."
    author = "OpenContracts Team"
    dependencies = ["requests"]
    supported_file_types = [FileTypeEnum.PDF]

    @dataclass
    class Settings:
        """Configuration schema for DoclingParser."""

        service_url: str = field(
            default="",
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.REQUIRED,
                    required=True,
                    description="URL of the Docling parser microservice",
                    env_var="DOCLING_PARSER_SERVICE_URL",
                )
            },
        )
        request_timeout: int = field(
            default=DOCLING_PARSER_REQUEST_TIMEOUT_SECONDS,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Request timeout in seconds",
                    env_var="DOCLING_PARSER_TIMEOUT",
                )
            },
        )
        use_cloud_run_iam_auth: bool = field(
            default=False,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Force Google Cloud Run IAM authentication",
                )
            },
        )
        extract_images: bool = field(
            default=True,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Extract images from PDF for multimodal processing",
                    env_var="DOCLING_EXTRACT_IMAGES",
                )
            },
        )
        image_format: str = field(
            default="jpeg",
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Format for extracted images (jpeg, png, webp)",
                    env_var="DOCLING_IMAGE_FORMAT",
                )
            },
        )
        image_quality: int = field(
            default=85,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="JPEG quality for extracted images (1-100)",
                    env_var="DOCLING_IMAGE_QUALITY",
                )
            },
        )
        image_dpi: int = field(
            default=150,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="DPI for cropped images",
                    env_var="DOCLING_IMAGE_DPI",
                )
            },
        )
        min_image_width: int = field(
            default=50,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Minimum width for extracted images (pixels)",
                    env_var="DOCLING_MIN_IMAGE_WIDTH",
                )
            },
        )
        min_image_height: int = field(
            default=50,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Minimum height for extracted images (pixels)",
                    env_var="DOCLING_MIN_IMAGE_HEIGHT",
                )
            },
        )
        max_pages_per_chunk: int = field(
            default=DEFAULT_MAX_PAGES_PER_CHUNK,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Maximum pages per parsing chunk for large documents",
                    env_var="DOCLING_MAX_PAGES_PER_CHUNK",
                )
            },
        )
        min_pages_for_chunking: int = field(
            default=DEFAULT_MIN_PAGES_FOR_CHUNKING,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description=(
                        "Page count threshold above which documents are "
                        "split into chunks for parsing"
                    ),
                    env_var="DOCLING_MIN_PAGES_FOR_CHUNKING",
                )
            },
        )
        max_concurrent_chunks: int = field(
            default=DEFAULT_MAX_CONCURRENT_CHUNKS,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Maximum concurrent chunk parsing requests",
                    env_var="DOCLING_MAX_CONCURRENT_CHUNKS",
                )
            },
        )
        max_chord_tasks: int = field(
            default=DEFAULT_MAX_CHORD_TASKS,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description=(
                        "Maximum chunk tasks fanned out across the Celery broker "
                        "as a chord before falling back to in-process parsing"
                    ),
                    env_var="DOCLING_MAX_CHORD_TASKS",
                )
            },
        )
        chunk_overlap: int = field(
            default=DEFAULT_CHUNK_OVERLAP,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description=(
                        "Pages each chunk's parse range overlaps its neighbours "
                        "so boundary-spanning structure survives reassembly"
                    ),
                    env_var="DOCLING_CHUNK_OVERLAP",
                )
            },
        )
        force_ocr: bool = field(
            default=False,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description=(
                        "Force OCR on every page, even where extractable text "
                        "already exists. Adds significant processing time."
                    ),
                    env_var="DOCLING_FORCE_OCR",
                )
            },
        )
        roll_up_groups: bool = field(
            default=True,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Roll up nested structural groups in the parsed hierarchy.",
                    env_var="DOCLING_ROLL_UP_GROUPS",
                )
            },
        )
        llm_enhanced_hierarchy: bool = field(
            default=False,
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description="Use an LLM to enhance detected document hierarchy/structure.",
                    env_var="DOCLING_LLM_ENHANCED_HIERARCHY",
                )
            },
        )

    chipper_class = ChipperDoclingParser

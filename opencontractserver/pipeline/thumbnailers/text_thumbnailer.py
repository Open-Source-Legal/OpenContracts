from doc_chipper.thumbnailers.text_thumbnailer import (
    TextThumbnailGenerator as ChipperTextThumbnailGenerator,
)

from opencontractserver.pipeline.base.doc_chipper import DocChipperThumbnailGenerator
from opencontractserver.pipeline.base.file_types import FileTypeEnum


class TextThumbnailGenerator(DocChipperThumbnailGenerator):
    """
    A thumbnail generator that creates thumbnails from text content, rendered
    by Doc Chipper.
    """

    title = "Text Thumbnail Generator"
    description = "Generates a thumbnail image from text content."
    author = "Your Name"
    dependencies = []
    supported_file_types = [FileTypeEnum.TXT]
    chipper_class = ChipperTextThumbnailGenerator

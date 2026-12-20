from doc_chipper.thumbnailers.docx_thumbnailer import (
    DocxThumbnailGenerator as ChipperDocxThumbnailGenerator,
)

from opencontractserver.pipeline.base.doc_chipper import DocChipperThumbnailGenerator
from opencontractserver.pipeline.base.file_types import FileTypeEnum


class DocxThumbnailGenerator(DocChipperThumbnailGenerator):
    """
    Thumbnail generator for DOCX files, rendered by Doc Chipper.

    Tries two approaches in order:
    1. Extract embedded thumbnail from the DOCX ZIP archive (docProps/thumbnail.jpeg)
    2. Fall back to generating a text-based thumbnail from the document content
    """

    title = "DOCX Thumbnail Generator"
    description = "Generates thumbnail images from DOCX documents."
    author = "OpenContracts Team"
    dependencies = []
    supported_file_types = [FileTypeEnum.DOCX]
    chipper_class = ChipperDocxThumbnailGenerator

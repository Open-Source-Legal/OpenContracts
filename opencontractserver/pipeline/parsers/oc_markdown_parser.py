import logging
import os
from typing import Optional

from doc_chipper.parsers.oc_markdown_parser import (
    MarkdownParser as ChipperMarkdownParser,
)

from opencontractserver.constants.document_processing import MARKDOWN_MIME_TYPE
from opencontractserver.documents.models import Document
from opencontractserver.pipeline.base.doc_chipper import (
    DocChipperParser,
    document_input,
)
from opencontractserver.pipeline.base.file_types import FileTypeEnum
from opencontractserver.types.dicts import OpenContractDocExport
from opencontractserver.utils.files import read_field_file_text

logger = logging.getLogger(__name__)


class MarkdownParser(DocChipperParser):
    """
    No-op parser for Markdown and CAML files.

    Stores the raw text content without creating structural annotations.
    Used for corpus article files (Readme.CAML) and other markdown documents
    that should be rendered by the frontend, not processed by the NLP pipeline.
    """

    title = "Markdown Parser"
    description = "Stores markdown/CAML files without NLP processing."
    author = "OpenContracts"
    dependencies = []
    supported_file_types = [FileTypeEnum.MD]
    chipper_class = ChipperMarkdownParser

    def _parse_document_impl(
        self, user_id: int, doc_id: int, **all_kwargs
    ) -> Optional[OpenContractDocExport]:
        document = Document.objects.get(pk=doc_id)

        if not document.txt_extract_file.name:
            logger.error(f"No txt file found for document {doc_id}")
            return None

        text_content = read_field_file_text(document.txt_extract_file)
        return self.parse_with_doc_chipper(
            document_input(
                document,
                text_content.encode("utf-8"),
                filename=os.path.basename(document.txt_extract_file.name),
                mime_type=MARKDOWN_MIME_TYPE,
            ),
            **all_kwargs,
        )

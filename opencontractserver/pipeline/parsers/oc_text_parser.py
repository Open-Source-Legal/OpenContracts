import logging
from dataclasses import dataclass, field
from typing import Optional, cast

from django.core.files.storage import default_storage
from doc_chipper.parsers.oc_text_parser import DEFAULT_CHUNKERS
from doc_chipper.parsers.oc_text_parser import TxtParser as ChipperTxtParser
from doc_chipper.parsers.text_chunkers import BaseTextChunker, ChunkerSpec

from opencontractserver.documents.models import Document
from opencontractserver.pipeline.base.doc_chipper import (
    DocChipperParser,
    doc_chipper_errors,
)
from opencontractserver.pipeline.base.file_types import FileTypeEnum
from opencontractserver.pipeline.base.settings_schema import (
    PipelineSetting,
    SettingType,
)
from opencontractserver.types.dicts import OpenContractDocExport

logger = logging.getLogger(__name__)


class TxtParser(DocChipperParser):
    """
    Parser that processes plain text documents into structural annotations.

    Chunking is Doc Chipper's (``doc_chipper.parsers.text_chunkers``): the
    parser runs one or more chunking strategies and stores each chunk as a
    ``SPAN_LABEL`` structural annotation. The default is a single
    sentence-level chunker, but operators can stack strategies (e.g. sentence
    + paragraph) to index multiple retrieval granularities at once.
    """

    title = "Text Parser"
    description = (
        "Parses plain text documents and splits them into configurable "
        "structural chunks (sentences, paragraphs, sliding windows)."
    )
    author = "OpenContracts"
    # The sentence strategy needs the optional ``spacy`` package, which is
    # only loaded when that strategy runs.
    dependencies = []
    supported_file_types = [FileTypeEnum.TXT]
    chipper_class = ChipperTxtParser

    @dataclass
    class Settings:
        """Configuration schema for :class:`TxtParser`."""

        # A list (rather than a single value) lets one parse run index the
        # document at multiple retrieval granularities at once.
        chunkers: list[ChunkerSpec] = field(
            default_factory=lambda: list(DEFAULT_CHUNKERS),
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL,
                    description=(
                        "Ordered list of chunking strategies applied to the "
                        "document text. Each entry is either a chunker name "
                        "(e.g. 'sentence') or a mapping with 'name' plus "
                        "strategy kwargs (e.g. {'name': 'sliding_window', "
                        "'window_size': 1200, 'overlap': 200}). Defaults to "
                        "['sentence']."
                    ),
                )
            },
        )

    def _chipper(self) -> ChipperTxtParser:
        return cast(ChipperTxtParser, self.doc_chipper_component())

    def _resolve_chunkers(
        self, override: Optional[list[ChunkerSpec]] = None
    ) -> list[BaseTextChunker]:
        """The chunkers a parse would use: ``override``, else the settings.

        Raises for an unknown strategy or invalid strategy kwargs, which is
        how the remote ingest worker validates its recipes at startup.
        """
        return self._chipper()._resolve_chunkers(override)

    def _parse_document_impl(
        self, user_id: int, doc_id: int, **all_kwargs
    ) -> Optional[OpenContractDocExport]:
        """
        Read the document's text from storage and chunk it.

        Call-time ``chunkers=[...]`` in ``all_kwargs`` overrides the
        per-component settings for this invocation only — useful for
        benchmark sweeps that want to compare strategies without touching
        ``PipelineSettings``.
        """
        document = Document.objects.get(pk=doc_id)

        if not document.txt_extract_file.name:
            logger.error(f"No txt file found for document {doc_id}")
            return None

        # Text mode keeps universal-newline handling, so character offsets
        # match what earlier parses of the same file stored.
        txt_path = document.txt_extract_file.name
        with default_storage.open(txt_path, mode="r") as txt_file:
            text_content = txt_file.read()

        return self.parse_text(
            text_content,
            title=document.title or "",
            description=document.description or "",
            doc_id=doc_id,
            **all_kwargs,
        )

    def parse_text(
        self,
        text_content: str,
        *,
        title: str = "",
        description: str = "",
        doc_id: int = 0,
        **all_kwargs,
    ) -> OpenContractDocExport:
        """Parse decoded text without storage or database access; preserve offsets."""
        with doc_chipper_errors():
            export = self._chipper().parse_text(
                text_content,
                title=title,
                description=description,
                doc_id=str(doc_id),
                **all_kwargs,
            )
        return cast(OpenContractDocExport, export)

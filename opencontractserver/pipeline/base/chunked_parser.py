"""
Base class for parsers that split large PDFs into page-range chunks.

Doc Chipper plans the chunks, parses each one and reassembles the results
(``doc_chipper.core.chunked_parser.BaseChunkedParser``). This class decides
where the chunks run:

* **In this process** (``_parse_document_impl`` / ``parse_pdf_bytes``): Doc
  Chipper parses every chunk in a thread pool. Used below the chunking
  threshold, in eager mode, and above ``max_chord_tasks``.
* **One Celery task per chunk** (``prepare_chunk_inputs`` →
  ``tasks/chunk_tasks.py`` → ``reassemble_and_finalize``): ``ingest_doc``
  dispatches a chord, and the chunk PDFs and results are handed between tasks
  through scratch storage (``pipeline/chunk_artifacts.py``).
"""

import io
import logging
from abc import abstractmethod
from typing import Any, ClassVar, Optional, cast

from django.core.files.storage import default_storage
from doc_chipper.core.chunked_parser import (
    BaseChunkedParser as ChipperBaseChunkedParser,
)
from doc_chipper.core.document import DocumentInput
from doc_chipper.core.exceptions import DocChipperError
from doc_chipper.types.dicts import OpenContractDocExport as ChipperDocExport
from doc_chipper.utils.pdf_splitting import split_pdf_by_page_range
from pypdf import PdfReader

from opencontractserver.constants import DEFAULT_MAX_CHORD_TASKS
from opencontractserver.constants.document_processing import PDF_MIME_TYPE
from opencontractserver.documents.models import Document
from opencontractserver.pipeline.base.doc_chipper import (
    DocChipperParser,
    doc_chipper_errors,
)
from opencontractserver.pipeline.base.exceptions import DocumentParsingError
from opencontractserver.pipeline.chunk_artifacts import (
    cleanup_chunk_artifacts,
    read_chunk_result,
    write_chunk_pdf,
)
from opencontractserver.types.dicts import OpenContractDocExport

logger = logging.getLogger(__name__)


class BaseChunkedParser(DocChipperParser):
    """
    A parser whose Doc Chipper counterpart chunks large PDFs.

    The chunking thresholds (``max_pages_per_chunk``, ``min_pages_for_chunking``,
    ``chunk_overlap``, ``max_concurrent_chunks``) are settings of the parser and
    are applied by Doc Chipper. ``max_chord_tasks`` is OpenContracts' own: it
    caps how many chunk tasks ``ingest_doc`` fans out.
    """

    @property
    @abstractmethod
    def chipper_class(self) -> type[ChipperBaseChunkedParser]:
        """The Doc Chipper chunked parser this adapter runs."""

    # Opt into the chunked parse path (overrides BaseParser default).
    supports_chunking: ClassVar[bool] = True

    # Ceiling on chord fan-out: ingest_doc dispatches one Celery task per chunk
    # only while chunk_count <= max_chord_tasks; above it, the document is parsed
    # in a single in-process task. Orthogonal to max_concurrent_chunks (which
    # only sizes the in-process thread pool) — see DEFAULT_MAX_CHORD_TASKS.
    max_chord_tasks: int = DEFAULT_MAX_CHORD_TASKS

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.max_chord_tasks = getattr(
            self.settings, "max_chord_tasks", DEFAULT_MAX_CHORD_TASKS
        )

    def _chunked(self) -> ChipperBaseChunkedParser:
        return cast(ChipperBaseChunkedParser, self.doc_chipper_component())

    @staticmethod
    def _chunk_origin(doc_id: int) -> DocumentInput:
        """The document a chunk belongs to, without its bytes: the chunk's own
        bytes are what is parsed, and its upload is named after ``doc_id``."""
        return DocumentInput(
            data=b"",
            filename=f"doc_{doc_id}.pdf",
            mime_type=PDF_MIME_TYPE,
            document_id=str(doc_id),
        )

    @staticmethod
    def _read_pdf(doc_id: int) -> bytes:
        document = Document.objects.get(pk=doc_id)
        doc_path = document.pdf_file.name
        if not doc_path:
            raise DocumentParsingError(
                f"Document {doc_id} has no PDF file associated", is_transient=False
            )
        with default_storage.open(doc_path, "rb") as fh:
            return fh.read()

    # ------------------------------------------------------------------
    # One Celery task per chunk
    # ------------------------------------------------------------------

    def prepare_chunk_inputs(self, doc_id: int) -> list[dict]:
        """Decide chunking for *doc_id* and, if chunking, write each chunk PDF
        to storage. Returns a descriptor per chunk (empty list if no chunking).

        Each descriptor: {chunk_index, page_offset, total_chunks, input_key}.
        Memory: the source PDF is read once and held in ``pdf_bytes``; chunks
        are split and written one at a time, so the honest peak bound is the
        source PDF plus one chunk PDF (not a single chunk alone).
        """
        pdf_bytes = self._read_pdf(doc_id)
        try:
            chunks = self._chunked().plan_chunks(pdf_bytes, label=str(doc_id))
        except DocChipperError as error:
            # ingest_doc auto-retries a DocumentParsingError raised here, and
            # an unreadable PDF or an invalid chunk setting never improves.
            raise ValueError(str(error)) from error
        if len(chunks) <= 1:
            return []

        reader = PdfReader(io.BytesIO(pdf_bytes))
        descriptors: list[dict] = []
        for idx, chunk in enumerate(chunks):
            # Split the overlap-extended parse range. ``page_offset`` is the parse
            # ``start`` (not ``core_start``): the chunk PDF's local page i is the
            # original document's page ``start + i``, so ``start`` is the only
            # offset that maps local pages back into global space. Reassembly
            # dedupes the overlapping pages by global index.
            chunk_bytes = split_pdf_by_page_range(
                pdf_bytes, chunk.start, chunk.end, reader=reader
            )
            input_key = write_chunk_pdf(doc_id, idx, chunk_bytes)
            descriptors.append(
                {
                    "chunk_index": idx,
                    "page_offset": chunk.start,
                    "total_chunks": len(chunks),
                    "input_key": input_key,
                }
            )
        return descriptors

    def _parse_single_chunk_impl(
        self,
        user_id: int,
        doc_id: int,
        chunk_pdf_bytes: bytes,
        chunk_index: int,
        total_chunks: int,
        page_offset: int,
        **all_kwargs: Any,
    ) -> Optional[OpenContractDocExport]:
        """Parse one chunk, once; the chunk task owns the retries.

        ``all_kwargs`` are the legacy ``parser_kwargs``. Stored settings win
        over them, as they do for a whole-document parse (issue #2115).

        Returns:
            The chunk's export with page indices local to the chunk, or
            ``None`` when the service returned nothing.
        """
        with doc_chipper_errors():
            export = self._chunked().parse_chunk(
                self._chunk_origin(doc_id),
                chunk_pdf_bytes,
                chunk_index=chunk_index,
                total_chunks=total_chunks,
                page_offset=page_offset,
                **self.merge_settings_into_kwargs(all_kwargs),
            )
        return cast(Optional[OpenContractDocExport], export)

    def reassemble_and_finalize(
        self,
        out_keys: list[str],
        page_offsets: list[int],
        doc_id: int,
        user_id: int,
        corpus_id: Optional[int] = None,
        save: bool = True,
    ) -> OpenContractDocExport:
        """Stream per-chunk result JSON from storage (one at a time), reassemble,
        run the post-reassembly step + enrichment, optionally persist, and clean
        up scratch artifacts. ``save=False`` is for tests that only want the
        merged structure.
        """
        document = Document.objects.get(pk=doc_id)
        doc_path = document.pdf_file.name
        if doc_path:
            with default_storage.open(doc_path, "rb") as fh:
                pdf_bytes = fh.read()
        else:
            pdf_bytes = b""

        chunk_results = (
            cast(ChipperDocExport, read_chunk_result(key)) for key in out_keys
        )
        with doc_chipper_errors():
            combined = cast(
                OpenContractDocExport,
                self._chunked().reassemble_chunks(
                    self._chunk_origin(doc_id), chunk_results, page_offsets, pdf_bytes
                ),
            )
        combined = self._run_enrichment_stage(user_id, doc_id, combined)

        # Always clean up scratch artifacts, even if save_parsed_data raises —
        # otherwise a storage/ORM failure orphans the chunk files under
        # chunk_scratch/doc_{id}/ (the chord link_error marks the doc FAILED
        # but never returns here to clean up).
        try:
            if save:
                self.save_parsed_data(user_id, doc_id, combined, corpus_id=corpus_id)
        finally:
            cleanup_chunk_artifacts(doc_id)
        return combined

    # ------------------------------------------------------------------
    # In this process
    # ------------------------------------------------------------------

    def _parse_document_impl(
        self, user_id: int, doc_id: int, **all_kwargs: Any
    ) -> Optional[OpenContractDocExport]:
        """Read the PDF from storage and parse it, chunking large inputs."""
        return self.parse_pdf_bytes(self._read_pdf(doc_id), doc_id=doc_id, **all_kwargs)

    def parse_pdf_bytes(
        self, pdf_bytes: bytes, *, doc_id: int = 0, **all_kwargs: Any
    ) -> OpenContractDocExport:
        """Parse raw PDF bytes without any database access.

        Doc Chipper counts pages, decides whether to chunk, parses the chunks
        (with per-chunk retry and back-off), reassembles them and runs the
        post-reassembly step.
        """
        try:
            return self.parse_bytes_with_doc_chipper(
                pdf_bytes, mime_type=PDF_MIME_TYPE, doc_id=doc_id, **all_kwargs
            )
        except IndexError as error:
            # Doc Chipper 0.3.0 indexes the last chunk even for an empty plan.
            with doc_chipper_errors():
                chunks = self._chunked().plan_chunks(pdf_bytes, label=str(doc_id))
            if not chunks:
                raise DocumentParsingError(
                    f"Document {doc_id} has no PDF pages", is_transient=False
                ) from error
            raise

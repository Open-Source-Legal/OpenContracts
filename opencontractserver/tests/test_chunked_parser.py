"""
Chunk orchestration that OpenContracts owns: which parsers chunk, preparing
chunk inputs for the Celery fan-out, and finalizing the reassembled result.

Planning, per-chunk parsing, retry and reassembly run in Doc Chipper and are
tested there (``tests/unit/test_chunked_parser.py``,
``test_chunk_reassembler.py``, ``test_pdf_splitting.py``). The Docling parser
is exercised end to end in ``test_doc_chipper_chunking.py``.
"""

import inspect

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import TestCase
from doc_chipper.core.chunked_parser import (
    BaseChunkedParser as ChipperBaseChunkedParser,
)
from doc_chipper.core.file_types import FileTypeEnum as ChipperFileTypeEnum
from doc_chipper.utils.pdf_splitting import get_pdf_page_count

from opencontractserver.documents.models import Document
from opencontractserver.pipeline.base.chunked_parser import BaseChunkedParser
from opencontractserver.pipeline.base.doc_chipper import DocChipperParser
from opencontractserver.pipeline.base.file_types import FileTypeEnum
from opencontractserver.pipeline.base.parser import BaseParser
from opencontractserver.pipeline.parsers.docling_parser_rest import DoclingParser
from opencontractserver.pipeline.parsers.oc_text_parser import TxtParser
from opencontractserver.pipeline.registry import get_all_parsers_cached
from opencontractserver.pipeline.utils import get_all_parsers
from opencontractserver.tests.helpers import make_test_pdf
from opencontractserver.types.dicts import OpenContractDocExport

User = get_user_model()


def _make_chunk_result(
    num_pages: int = 2,
    annotations: list | None = None,
    relationships: list | None = None,
    content: str = "chunk text",
) -> OpenContractDocExport:
    """Build a minimal chunk result with local 0-based page indices."""
    pawls: list = []
    for i in range(num_pages):
        pawls.append(
            {
                "page": {"width": 612, "height": 792, "index": i},
                "tokens": [
                    {"x": 10, "y": 10, "width": 50, "height": 12, "text": f"tok_{i}"}
                ],
            }
        )

    if annotations is None:
        annotations = [
            {
                "id": "ann-1",
                "annotationLabel": "Paragraph",
                "rawText": "sample",
                "page": 0,
                "annotation_json": {
                    "0": {
                        "bounds": {
                            "left": 10,
                            "top": 10,
                            "right": 60,
                            "bottom": 22,
                        },
                        "tokensJsons": [{"pageIndex": 0, "tokenIndex": 0}],
                        "rawText": "sample",
                    }
                },
                "parent_id": None,
                "annotation_type": "TOKEN_LABEL",
                "structural": True,
            }
        ]

    return {
        "title": "Test Doc",
        "content": content,
        "description": "desc",
        "pawls_file_content": pawls,
        "page_count": num_pages,
        "doc_labels": ["Contract"],
        "labelled_text": annotations,
        "relationships": relationships or [],
    }


class _FakeChipperChunkedParser(ChipperBaseChunkedParser):
    """The Doc Chipper side of the fake: one fixed result per chunk."""

    title = "Fake Chunked"
    description = "test"
    author = "test"
    supported_file_types = [ChipperFileTypeEnum.PDF]
    # Force chunking at a low threshold for tests.
    max_pages_per_chunk = 2
    min_pages_for_chunking = 2
    # This double returns a fixed-size fake result that does not model overlap
    # pages, so it exercises the offset/dispatch mechanics with overlap disabled
    # (overlap=2 would also be invalid against max_pages_per_chunk=2).
    chunk_overlap = 0

    def _parse_single_chunk_impl(
        self,
        document,
        chunk_pdf_bytes,
        chunk_index,
        total_chunks,
        page_offset,
        **all_kwargs,
    ):
        n = get_pdf_page_count(chunk_pdf_bytes)
        return _make_chunk_result(num_pages=n, content=f"chunk{chunk_index}")


class _FakeChunkedParser(BaseChunkedParser):
    """Minimal concrete chunked parser for orchestration tests."""

    title = "Fake Chunked"
    description = "test"
    author = "test"
    supported_file_types = [FileTypeEnum.PDF]
    chipper_class = _FakeChipperChunkedParser

    def __init__(self, **kwargs):
        # An explicit (empty) settings snapshot: never read PipelineSettings.
        super().__init__(component_settings={})


class TestSupportsChunkingFlag(TestCase):
    """The supports_chunking capability flag is set correctly per parser."""

    def test_base_parser_defaults_to_false(self):
        self.assertFalse(BaseParser.supports_chunking)

    def test_chunked_base_is_true(self):
        self.assertTrue(BaseChunkedParser.supports_chunking)

    def test_docling_parser_supports_chunking(self):
        self.assertTrue(DoclingParser.supports_chunking)

    def test_non_paginated_parser_does_not_support_chunking(self):
        # TxtParser extends BaseParser directly and must not opt in.
        self.assertFalse(TxtParser.supports_chunking)

    def test_all_registered_parsers_flag_matches_chunked_lineage(self):
        # Registry-driven: prove the orchestrator's introspection is correct for
        # *every* registered parser (current and future), not just the two
        # enumerated above. The flag must be True iff the parser is a
        # BaseChunkedParser subclass.
        parsers = get_all_parsers()
        self.assertTrue(parsers, "no parsers discovered by get_all_parsers()")
        for parser_cls in parsers:
            expected = issubclass(parser_cls, BaseChunkedParser)
            self.assertEqual(
                parser_cls.supports_chunking,
                expected,
                msg=(
                    f"{parser_cls.__name__}.supports_chunking="
                    f"{parser_cls.supports_chunking} but chunked-lineage="
                    f"{expected}"
                ),
            )


class TestAdapterBasesAreNotParsers(TestCase):
    """A base with no Doc Chipper parser to run is not a selectable parser."""

    def test_adapter_bases_are_abstract_and_left_out_of_the_registry(self):
        registered = {
            definition.class_name.rsplit(".", 1)[-1]
            for definition in get_all_parsers_cached()
        }
        self.assertIn(DoclingParser.__name__, registered)
        for base in (DocChipperParser, BaseChunkedParser):
            with self.subTest(base=base.__name__):
                self.assertTrue(inspect.isabstract(base))
                self.assertNotIn(base.__name__, registered)

    def test_a_base_without_a_doc_chipper_parser_cannot_be_instantiated(self):
        with self.assertRaises(TypeError):
            BaseChunkedParser(component_settings={})  # type: ignore[abstract]


# ======================================================================
# prepare_chunk_inputs / reassemble_and_finalize orchestration tests
# ======================================================================


class TestPrepareChunkInputs(TestCase):
    def _make_doc(self, pages: int) -> Document:
        user = User.objects.create_user(username="cp", password="x")
        doc = Document(creator=user, title="t")
        doc.save()
        doc.pdf_file.save(f"doc_{doc.id}.pdf", ContentFile(make_test_pdf(pages)))
        return doc

    def test_below_threshold_returns_empty(self):
        doc = self._make_doc(1)  # threshold is 2
        parser = _FakeChunkedParser()
        self.assertEqual(parser.prepare_chunk_inputs(doc.id), [])

    def test_large_doc_writes_chunk_pdfs_and_returns_descriptors(self):
        from opencontractserver.pipeline.chunk_artifacts import (
            chunk_input_key,
            read_chunk_pdf,
        )

        doc = self._make_doc(5)  # max 2/chunk -> chunks (0,2)(2,4)(4,5)
        parser = _FakeChunkedParser()
        descriptors = parser.prepare_chunk_inputs(doc.id)
        self.assertEqual(len(descriptors), 3)
        self.assertEqual(descriptors[0]["chunk_index"], 0)
        self.assertEqual(descriptors[0]["page_offset"], 0)
        self.assertEqual(descriptors[0]["total_chunks"], 3)
        self.assertEqual(descriptors[0]["input_key"], chunk_input_key(doc.id, 0))
        self.assertEqual(
            get_pdf_page_count(read_chunk_pdf(descriptors[0]["input_key"])), 2
        )
        self.assertEqual(
            get_pdf_page_count(read_chunk_pdf(descriptors[2]["input_key"])), 1
        )


class TestReassembleAndFinalize(TestCase):
    def test_streams_results_and_returns_combined(self):
        from opencontractserver.pipeline.chunk_artifacts import write_chunk_result

        user = User.objects.create_user(username="rf", password="x")
        doc = Document(creator=user, title="t")
        doc.save()
        out0 = write_chunk_result(doc.id, 0, _make_chunk_result(num_pages=2))
        out1 = write_chunk_result(doc.id, 1, _make_chunk_result(num_pages=2))
        parser = _FakeChunkedParser()
        combined = parser.reassemble_and_finalize(
            out_keys=[out0, out1],
            page_offsets=[0, 2],
            doc_id=doc.id,
            user_id=user.id,
            corpus_id=None,
            save=False,
        )
        indices = [p["page"]["index"] for p in combined["pawls_file_content"]]
        self.assertEqual(indices, [0, 1, 2, 3])

    def test_cleans_up_scratch_artifacts_even_when_save_raises(self):
        """A storage/ORM failure in save_parsed_data must not orphan the chunk
        scratch artifacts — cleanup runs in a finally block (review bug 2)."""
        from unittest.mock import patch

        from django.core.files.storage import default_storage

        from opencontractserver.pipeline.chunk_artifacts import write_chunk_result

        user = User.objects.create_user(username="rf_save_fail", password="x")
        doc = Document(creator=user, title="t")
        doc.save()
        out0 = write_chunk_result(doc.id, 0, _make_chunk_result(num_pages=2))
        out1 = write_chunk_result(doc.id, 1, _make_chunk_result(num_pages=2))
        self.assertTrue(default_storage.exists(out0))
        self.assertTrue(default_storage.exists(out1))

        parser = _FakeChunkedParser()
        with patch.object(parser, "save_parsed_data", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                parser.reassemble_and_finalize(
                    out_keys=[out0, out1],
                    page_offsets=[0, 2],
                    doc_id=doc.id,
                    user_id=user.id,
                    corpus_id=None,
                    save=True,
                )

        # Despite the save failure, no scratch artifacts are left behind.
        self.assertFalse(default_storage.exists(out0))
        self.assertFalse(default_storage.exists(out1))

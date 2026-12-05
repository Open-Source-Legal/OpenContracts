"""In-tree pipeline components and their Doc Chipper counterparts agree.

Doc Chipper (``doc-chipper`` on PyPI, package ``doc_chipper``) is this
pipeline extracted into a standalone library. Each case below runs the in-tree
component and the Doc Chipper one on the same input and the same stubbed
service response, then compares what each sent to the service and what each
returned. The in-tree components are replaced by adapters over Doc Chipper one
family at a time; a case is deleted with the in-tree code it compares.

Both sides get explicit ``component_settings`` and Doc Chipper an empty
``environ``, so neither the ``PipelineSettings`` row nor the process
environment takes part.
"""

from __future__ import annotations

import base64
import io
from typing import Any, Callable
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, TestCase
from doc_chipper.converters.gotenberg_converter import (
    GotenbergFileConverter as ChipperGotenberg,
)
from doc_chipper.core.document import DocumentInput
from doc_chipper.parsers.docling_parser_rest import DoclingParser as ChipperDocling
from doc_chipper.parsers.docxodus_parser import DocxodusServiceParser as ChipperDocxodus
from doc_chipper.parsers.oc_text_parser import TxtParser as ChipperTxt
from doc_chipper.parsers.warp_ingest_parser import WarpIngestParser as ChipperWarp
from doc_chipper.thumbnailers.pdf_thumbnailer import (
    PdfThumbnailGenerator as ChipperPdfThumbnail,
)
from doc_chipper.thumbnailers.text_thumbnailer import (
    TextThumbnailGenerator as ChipperTextThumbnail,
)
from pypdf import PdfReader, PdfWriter
from typing_extensions import is_typeddict

from opencontractserver.pipeline.file_converters.gotenberg_converter import (
    GotenbergFileConverter,
)
from opencontractserver.pipeline.parsers.docling_parser_rest import DoclingParser
from opencontractserver.pipeline.parsers.docxodus_parser import DocxodusServiceParser
from opencontractserver.pipeline.parsers.oc_text_parser import TxtParser
from opencontractserver.pipeline.parsers.warp_ingest_parser import WarpIngestParser
from opencontractserver.pipeline.thumbnailers.pdf_thumbnailer import (
    PdfThumbnailGenerator,
)
from opencontractserver.pipeline.thumbnailers.text_thumbnailer import (
    TextThumbnailGenerator,
)

DOC_ID = 7
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
TEXT = (
    "MASTER SERVICES AGREEMENT\n\n"
    "1. Term. This Agreement begins on the Effective Date and continues for "
    "three years.\n\n"
    "2. Fees. Customer shall pay the fees in Exhibit A within thirty days of "
    "invoice.\n\n"
    "3. Governing Law. This Agreement is governed by the laws of Delaware.\n"
)


def _pdf(page_count: int) -> bytes:
    writer = PdfWriter()
    for _ in range(page_count):
        writer.add_blank_page(width=612, height=792)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def _pawls_page(index: int, text: str) -> dict[str, Any]:
    return {
        "page": {"width": 612, "height": 792, "index": index},
        "tokens": [{"x": 72, "y": 72, "width": 60, "height": 12, "text": text}],
    }


def _token_annotation(annotation_id: str, page: int, text: str) -> dict[str, Any]:
    return {
        "id": annotation_id,
        "annotationLabel": "Paragraph",
        "rawText": text,
        "page": page,
        "annotationJson": {
            str(page): {
                "bounds": {"left": 72, "top": 72, "right": 132, "bottom": 84},
                "tokensJsons": [{"pageIndex": page, "tokenIndex": 0}],
                "rawText": text,
            }
        },
        "parent_id": None,
        "annotation_type": "TOKEN_LABEL",
        "structural": True,
    }


def _docling_response(page_count: int) -> dict[str, Any]:
    """What the Docling service returns for a PDF of ``page_count`` pages."""
    words = [f"Clause{i}" for i in range(page_count)]
    return {
        "title": "Agreement",
        "content": " ".join(words),
        "description": "",
        "pawlsFileContent": [_pawls_page(i, word) for i, word in enumerate(words)],
        "pageCount": page_count,
        "docLabels": [],
        "labelledText": [
            _token_annotation(f"text-{i}", i, word) for i, word in enumerate(words)
        ],
        "relationships": [],
    }


def _warp_response() -> dict[str, Any]:
    export = _docling_response(1)
    return {
        "page_dim": [[612, 792]],
        "num_pages": 1,
        "result": {
            "title": "Agreement",
            "content": export["content"],
            "description": "",
            "pawls_file_content": export["pawlsFileContent"],
            "page_count": 1,
            "doc_labels": [],
            "labelled_text": export["labelledText"],
            "relationships": [],
        },
    }


def _docxodus_response() -> dict[str, Any]:
    return {
        "title": "Agreement",
        "content": "Term. Fees.",
        "description": "",
        "pawlsFileContent": [],
        "pageCount": 1,
        "docLabels": [],
        "labelledText": [
            {
                "id": "p-1",
                "annotationLabel": "Paragraph",
                "rawText": "Term.",
                "page": 0,
                "annotationJson": {"start": 0, "end": 5},
                "parentId": None,
                "annotationType": "SPAN_LABEL",
                "structural": True,
            }
        ],
        "relationships": [],
    }


class _Service:
    """A stub ``requests.post`` that records each request it answers."""

    def __init__(self, respond: Callable[[dict[str, Any]], Any]):
        self._respond = respond
        self.requests: list[dict[str, Any]] = []

    def __call__(self, url: str, **kwargs: Any) -> MagicMock:
        request = {"url": url, **self._comparable(kwargs)}
        self.requests.append(request)
        payload = self._respond(request)
        response = MagicMock()
        response.status_code = 200
        response.raise_for_status.return_value = None
        if isinstance(payload, bytes):
            response.content = payload
            response.headers = {"Content-Type": "application/pdf"}
        else:
            response.json.return_value = payload
            response.text = "ok"
        return response

    @staticmethod
    def _comparable(kwargs: dict[str, Any]) -> dict[str, Any]:
        """Request fields as plain values: uploads become (name, bytes, type)."""
        comparable = {k: v for k, v in kwargs.items() if k != "files"}
        if "files" in kwargs:
            comparable["files"] = {
                field: (
                    upload[0],
                    upload[1].read() if hasattr(upload[1], "read") else upload[1],
                    *upload[2:],
                )
                for field, upload in kwargs["files"].items()
            }
        return comparable


def _both(
    respond: Callable[[dict[str, Any]], Any],
    in_tree: Callable[[], Any],
    doc_chipper: Callable[[], Any],
) -> tuple[Any, list[dict[str, Any]], Any, list[dict[str, Any]]]:
    """Run each implementation against its own copy of the stubbed service."""
    results = []
    for run in (in_tree, doc_chipper):
        service = _Service(respond)
        with patch("requests.post", side_effect=service):
            results += [run(), service.requests]
    return results[0], results[1], results[2], results[3]


class ParserParityTests(SimpleTestCase):
    maxDiff = None

    def test_text_parser_chunkers(self) -> None:
        for chunkers in (
            [{"name": "paragraph"}],
            [{"name": "sliding_window", "window_size": 80, "overlap": 20}],
        ):
            with self.subTest(chunkers=chunkers):
                settings = {"chunkers": chunkers}
                in_tree = TxtParser(component_settings=settings).parse_text(
                    TEXT, title="msa.txt"
                )
                chipper = ChipperTxt(
                    component_settings=settings, environ={}
                ).parse_document(
                    DocumentInput(
                        data=TEXT.encode(),
                        filename="msa.txt",
                        mime_type="text/plain",
                        title="msa.txt",
                    )
                )
                self.assertTrue(in_tree["labelled_text"])
                self.assertEqual(in_tree, chipper)

    def test_docxodus_parser(self) -> None:
        settings = {"service_url": "http://docxodus.test/parse"}
        docx = b"PK\x03\x04 not a real docx; the service is stubbed"
        in_tree, sent, chipper, chipper_sent = _both(
            lambda request: _docxodus_response(),
            lambda: DocxodusServiceParser(component_settings=settings).parse_docx_bytes(
                docx, title="msa.docx"
            ),
            lambda: ChipperDocxodus(
                component_settings=settings, environ={}
            ).parse_document(
                DocumentInput(
                    data=docx,
                    filename="msa.docx",
                    mime_type=DOCX_MIME,
                    title="msa.docx",
                )
            ),
        )
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent, chipper_sent)
        self.assertEqual(in_tree["labelled_text"][0]["annotation_type"], "SPAN_LABEL")
        self.assertEqual(in_tree, chipper)

    def test_warp_ingest_parser(self) -> None:
        settings = {"service_url": "http://warp.test/api/parse", "api_key": "k"}
        pdf = _pdf(1)
        in_tree, sent, chipper, chipper_sent = _both(
            lambda request: _warp_response(),
            lambda: WarpIngestParser(component_settings=settings).parse_pdf_bytes(
                pdf, title="msa.pdf"
            ),
            lambda: ChipperWarp(component_settings=settings, environ={}).parse_document(
                DocumentInput(
                    data=pdf,
                    filename="msa.pdf",
                    mime_type="application/pdf",
                    title="msa.pdf",
                )
            ),
        )
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent, chipper_sent)
        self.assertEqual(len(in_tree["labelled_text"]), 1)
        self.assertEqual(in_tree, chipper)

    def _docling_settings(self, **overrides: Any) -> dict[str, Any]:
        return {
            "service_url": "http://docling.test/parse/",
            "extract_images": False,
            "max_concurrent_chunks": 1,
            **overrides,
        }

    @staticmethod
    def _docling_respond(request: dict[str, Any]) -> dict[str, Any]:
        """Answer with one token and one annotation per uploaded page."""
        chunk = base64.b64decode(request["json"]["pdf_base64"])
        return _docling_response(len(PdfReader(io.BytesIO(chunk)).pages))

    def _assert_docling_parity(self, pdf: bytes, settings: dict[str, Any]) -> int:
        in_tree, sent, chipper, chipper_sent = _both(
            self._docling_respond,
            lambda: DoclingParser(component_settings=settings).parse_pdf_bytes(
                pdf, doc_id=DOC_ID
            ),
            # Docling names each upload after the document id.
            lambda: ChipperDocling(
                component_settings=settings, environ={}
            ).parse_document(
                DocumentInput(
                    data=pdf,
                    filename="msa.pdf",
                    mime_type="application/pdf",
                    document_id=str(DOC_ID),
                )
            ),
        )
        self.assertEqual(sent, chipper_sent)
        self.assertEqual(in_tree["page_count"], len(PdfReader(io.BytesIO(pdf)).pages))
        self.assertEqual(in_tree, chipper)
        return len(sent)

    def test_docling_parser_single_request(self) -> None:
        requests_sent = self._assert_docling_parity(_pdf(2), self._docling_settings())
        self.assertEqual(requests_sent, 1)

    def test_docling_parser_chunked(self) -> None:
        """A 7-page PDF split into 3-page chunks is reassembled the same way."""
        requests_sent = self._assert_docling_parity(
            _pdf(7),
            self._docling_settings(
                max_pages_per_chunk=3, min_pages_for_chunking=4, chunk_overlap=0
            ),
        )
        self.assertEqual(requests_sent, 3)


class ConverterParityTests(TestCase):
    """The in-tree converter takes its settings from the database row only."""

    def test_gotenberg_converter(self) -> None:
        call = {"service_url": "http://gotenberg.test"}
        converted = _pdf(1)
        in_tree, sent, chipper, chipper_sent = _both(
            lambda request: converted,
            lambda: GotenbergFileConverter().convert_to_pdf(
                b"legacy word bytes", "msa.doc", **call
            ),
            lambda: ChipperGotenberg(environ={}).convert_to_pdf(
                b"legacy word bytes", "msa.doc", **call
            ),
        )
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent, chipper_sent)
        self.assertEqual(in_tree, converted)
        self.assertEqual(in_tree, chipper)


class ThumbnailParityTests(SimpleTestCase):
    def test_text_thumbnail(self) -> None:
        in_tree = TextThumbnailGenerator(component_settings={})
        chipper = ChipperTextThumbnail(component_settings={}, environ={})
        expected = in_tree._generate_thumbnail_impl(TEXT, None)
        self.assertIsNotNone(expected)
        self.assertEqual(expected, chipper._generate_thumbnail_impl(TEXT, None))

    def test_pdf_thumbnail(self) -> None:
        pdf = _pdf(1)
        in_tree = PdfThumbnailGenerator(component_settings={})
        chipper = ChipperPdfThumbnail(component_settings={}, environ={})
        expected = in_tree._generate_thumbnail_impl(None, pdf)
        self.assertIsNotNone(expected)
        self.assertEqual(expected, chipper._generate_thumbnail_impl(None, pdf))


class ExportTypeParityTests(SimpleTestCase):
    """``types/dicts.py`` exists in both codebases until one package owns it."""

    def test_shared_export_types_have_the_same_keys(self) -> None:
        from doc_chipper.types import dicts as chipper_dicts

        from opencontractserver.types import dicts as in_tree_dicts

        shared = [
            name
            for name, value in vars(in_tree_dicts).items()
            if is_typeddict(value)
            and value.__module__ == in_tree_dicts.__name__
            and is_typeddict(getattr(chipper_dicts, name, None))
        ]
        self.assertIn("OpenContractDocExport", shared)
        for name in shared:
            in_tree, chipper = getattr(in_tree_dicts, name), getattr(
                chipper_dicts, name
            )
            with self.subTest(type=name):
                self.assertEqual(in_tree.__required_keys__, chipper.__required_keys__)
                # Doc Chipper may add optional keys, which importers ignore.
                self.assertLessEqual(
                    in_tree.__optional_keys__, chipper.__optional_keys__
                )

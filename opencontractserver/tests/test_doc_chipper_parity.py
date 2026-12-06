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

import io
from typing import Any, Callable
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, TestCase
from doc_chipper.converters.gotenberg_converter import (
    GotenbergFileConverter as ChipperGotenberg,
)
from doc_chipper.thumbnailers.pdf_thumbnailer import (
    PdfThumbnailGenerator as ChipperPdfThumbnail,
)
from doc_chipper.thumbnailers.text_thumbnailer import (
    TextThumbnailGenerator as ChipperTextThumbnail,
)
from pypdf import PdfWriter
from typing_extensions import is_typeddict

from opencontractserver.pipeline.file_converters.gotenberg_converter import (
    GotenbergFileConverter,
)
from opencontractserver.pipeline.thumbnailers.pdf_thumbnailer import (
    PdfThumbnailGenerator,
)
from opencontractserver.pipeline.thumbnailers.text_thumbnailer import (
    TextThumbnailGenerator,
)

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

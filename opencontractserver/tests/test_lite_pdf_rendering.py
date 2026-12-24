"""Page rendering with PDFium, the lite profile's replacement for Poppler.

The tests render real PDFs, in the real child process unless they say otherwise.
The positions of the marks are what redaction and the FUNSD export depend on, so
they are measured in the images rather than assumed.
"""

from __future__ import annotations

import io
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pdf2image
from django.test import SimpleTestCase
from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import NameObject, RectangleObject
from reportlab.pdfgen import canvas

from opencontractserver.lite import pdf_rendering
from opencontractserver.lite.pdf_rendering import (
    convert_from_bytes,
    use_pdfium_for_pdf2image,
)

_PAGE = (600, 800)
# One point per pixel, so positions in the image are positions on the page.
_DPI = 72


def _pdf(pages: int = 1) -> bytes:
    """``pages`` white pages; page n has a black square at (100 * n, 100)."""
    stream = io.BytesIO()
    drawing = canvas.Canvas(stream, pagesize=_PAGE)
    for number in range(1, pages + 1):
        # reportlab measures from the bottom of the page.
        drawing.rect(100 * number, _PAGE[1] - 150, 50, 50, stroke=0, fill=1)
        drawing.showPage()
    drawing.save()
    return stream.getvalue()


def _edit(pdf: bytes, change) -> bytes:
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(pdf)))
    change(writer.pages[0])
    stream = io.BytesIO()
    writer.write(stream)
    return stream.getvalue()


def _mark(image) -> tuple[int, int, int, int]:
    """The box around the dark pixels."""
    return image.convert("L").point(lambda value: 255 * (value < 128)).getbbox()


class PdfiumRenderingTests(SimpleTestCase):
    def test_every_page_in_order_at_the_requested_resolution(self):
        images = convert_from_bytes(_pdf(pages=3), dpi=_DPI)
        self.assertEqual([image.size for image in images], [_PAGE] * 3)
        self.assertEqual([image.mode for image in images], ["RGB"] * 3)
        self.assertEqual(
            [_mark(image) for image in images],
            [(100 * n, 100, 100 * n + 50, 150) for n in (1, 2, 3)],
        )
        (double,) = convert_from_bytes(_pdf(), dpi=2 * _DPI)
        self.assertEqual(double.size, (1200, 1600))

    def test_a_range_of_pages(self):
        (second,) = convert_from_bytes(_pdf(3), dpi=_DPI, first_page=2, last_page=2)
        self.assertEqual(_mark(second)[0], 200)
        # As with Poppler, a range that runs past the end stops at the end.
        self.assertEqual(
            len(convert_from_bytes(_pdf(3), dpi=_DPI, first_page=2, last_page=9)), 2
        )

    def test_a_size_in_pixels(self):
        (exact,) = convert_from_bytes(_pdf(), size=(754, 1000))
        self.assertEqual(exact.size, (754, 1000))
        (by_width,) = convert_from_bytes(_pdf(), size=(300, None))
        self.assertEqual(by_width.size, (300, 400))

    def test_a_cropped_page_is_drawn_whole(self):
        """PAWLs measures the full page; drawing the crop box moves redactions."""
        cropped = _edit(
            _pdf(),
            lambda page: setattr(page, "cropbox", RectangleObject((50, 50, 400, 780))),
        )
        (image,) = convert_from_bytes(cropped, dpi=_DPI)
        self.assertEqual(image.size, _PAGE)
        self.assertEqual(_mark(image), (100, 100, 150, 150))

    def test_a_page_that_inherits_its_size_is_drawn_whole(self):
        """PDFium reports US Letter for a media box on the parent node."""

        def inherit(page, **boxes):
            del page["/MediaBox"]
            for name, box in boxes.items():
                page["/Parent"].get_object()[NameObject(f"/{name}")] = RectangleObject(
                    box
                )

        whole = (0, 0, *_PAGE)
        for boxes in (
            {"MediaBox": whole},
            {"MediaBox": whole, "CropBox": (50, 50, 400, 780)},
        ):
            with self.subTest(boxes=boxes):
                pdf = _edit(_pdf(), lambda page: inherit(page, **boxes))
                (image,) = convert_from_bytes(pdf, dpi=_DPI)
                self.assertEqual(image.size, _PAGE)
                self.assertEqual(_mark(image), (100, 100, 150, 150))

    def test_a_rotated_page_is_drawn_as_it_is_read(self):
        (image,) = convert_from_bytes(_edit(_pdf(), lambda p: p.rotate(90)), dpi=_DPI)
        self.assertEqual(image.size, (800, 600))
        self.assertEqual(_mark(image), (650, 100, 700, 150))

    def test_a_file_that_is_not_a_pdf_is_an_error(self):
        with self.assertRaisesMessage(ValueError, "Could not render the PDF"):
            convert_from_bytes(b"not a pdf")

    def test_pages_can_be_rendered_from_several_threads(self):
        """PDFium corrupts memory when two threads of one process use it."""
        pdf = _pdf(pages=3)
        sizes: list[tuple[int, int]] = []
        threads = [
            threading.Thread(
                target=lambda: sizes.extend(
                    image.size for image in convert_from_bytes(pdf, dpi=_DPI)
                )
            )
            for _ in range(4)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sizes, [_PAGE] * 12)


class ChildProcessTests(SimpleTestCase):
    """The child process's side, run in this process."""

    def _render(self, pdf: bytes, *options: str) -> dict[str, Image.Image]:
        """The files that ``options`` make of ``pdf``, by name."""
        folder = self.enterContext(tempfile.TemporaryDirectory())
        with (
            mock.patch("sys.argv", ["pdf_rendering.py", folder, *options]),
            mock.patch("sys.stdin", SimpleNamespace(buffer=io.BytesIO(pdf))),
        ):
            pdf_rendering.main()
        files = {}
        for path in Path(folder).iterdir():
            with Image.open(path) as image:
                files[path.name] = image.convert("RGB")
        return files

    def test_a_file_for_each_requested_page(self):
        files = self._render(
            _pdf(pages=3), f"--dpi={_DPI}", "--first-page=2", "--last-page=9"
        )
        self.assertEqual(sorted(files), ["00000002.png", "00000003.png"])
        self.assertEqual(_mark(files["00000002.png"]), (200, 100, 250, 150))

    def test_the_whole_page_at_an_exact_size(self):
        cropped = _edit(
            _pdf(),
            lambda page: setattr(page, "cropbox", RectangleObject((50, 50, 400, 780))),
        )
        # Not the page's proportions: scaled to the width, then stretched.
        files = self._render(cropped, "--width=300", "--height=300")
        self.assertEqual(files["00000001.png"].size, (300, 300))
        left, top, right, bottom = _mark(files["00000001.png"])
        for measured, expected in ((left, 50), (right, 75), (top, 37), (bottom, 56)):
            self.assertAlmostEqual(measured, expected, delta=1)


class CallersUsePdfiumTests(SimpleTestCase):
    """The code that calls pdf2image, with no Poppler to be found."""

    def setUp(self):
        self.enterContext(mock.patch.object(pdf2image, "convert_from_bytes"))
        self.enterContext(mock.patch.dict("os.environ", {"PATH": ""}))
        use_pdfium_for_pdf2image()

    def test_thumbnails(self):
        from doc_chipper.utils.pdf_thumbnail import pdf_thumbnail_from_bytes

        thumbnail = pdf_thumbnail_from_bytes(_pdf())
        self.assertIsNotNone(thumbnail)
        self.assertEqual(thumbnail[1], "jpg")

    def test_redaction_covers_the_marked_words(self):
        from pdfredact.utils import redact_pdf_to_images

        (image,) = redact_pdf_to_images(
            _pdf(),
            [{"page": {"width": 600, "height": 800, "index": 0}, "tokens": []}],
            [
                [
                    {
                        "bounds": {
                            "left": 300,
                            "top": 400,
                            "right": 350,
                            "bottom": 420,
                        },
                        "tokensJsons": [],
                        "rawText": "secret",
                    }
                ]
            ],
            dpi=_DPI,
        )
        self.assertEqual(_mark(image), (100, 100, 351, 421))

"""Upload type detection: what a file is, from its first bytes."""

import io
import zipfile
from collections.abc import Mapping

from django.test import SimpleTestCase
from docx import Document as DocxDocument
from openpyxl import Workbook
from PIL import Image
from pptx import Presentation

from opencontractserver.constants.document_processing import (
    DOCX_MIME_TYPE,
    MIME_SNIFF_BYTES,
    PDF_MIME_TYPE,
    PPTX_MIME_TYPE,
    XLSX_MIME_TYPE,
)
from opencontractserver.pipeline.registry import get_allowed_mime_types
from opencontractserver.utils.mime_sniffing import sniff_mime_type


def _saved(document) -> bytes:
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _image(image_format: str) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(buffer, image_format)
    return buffer.getvalue()


def _zip(*names: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name in names:
            archive.writestr(name, "x")
    return buffer.getvalue()


class SniffMimeTypeTests(SimpleTestCase):
    def assert_sniffed(self, cases: Mapping[str, tuple[bytes, str | None]]) -> None:
        for name, (data, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(sniff_mime_type(data), expected)
                # A streamed upload is judged by its header alone.
                self.assertEqual(sniff_mime_type(data[:MIME_SNIFF_BYTES]), expected)

    def test_documents(self):
        self.assert_sniffed(
            {
                "pdf": (b"%PDF-1.7\n%%EOF", PDF_MIME_TYPE),
                "pdf after a byte order mark": (
                    b"\xef\xbb\xbf%PDF-1.7\n%%EOF",
                    PDF_MIME_TYPE,
                ),
                "docx": (_saved(DocxDocument()), DOCX_MIME_TYPE),
                "xlsx": (_saved(Workbook()), XLSX_MIME_TYPE),
                "pptx": (_saved(Presentation()), PPTX_MIME_TYPE),
                "docx that lists other parts first": (
                    _zip(
                        "[Content_Types].xml",
                        "_rels/.rels",
                        *(f"customXml/item{n}.xml" for n in range(6)),
                        "word/document.xml",
                    ),
                    DOCX_MIME_TYPE,
                ),
            }
        )

    def test_an_archive_is_not_an_office_document(self):
        """DOCX is an accepted upload, so a ZIP must never be taken for one."""
        self.assert_sniffed(
            {
                "zip": (_zip("a.txt"), "application/zip"),
                "empty zip": (_zip(), "application/zip"),
                "zip with a folder called word": (
                    _zip("notes.txt", "word/a.txt"),
                    "application/zip",
                ),
                "zip that names a word part in its text": (
                    _zip("[Content_Types].xml", "see word/document.xml"),
                    "application/zip",
                ),
            }
        )

    def test_images(self):
        self.assert_sniffed(
            {
                "png": (_image("PNG"), "image/png"),
                "jpeg": (_image("JPEG"), "image/jpeg"),
                "gif": (_image("GIF"), "image/gif"),
                "webp": (_image("WEBP"), "image/webp"),
                "tiff": (_image("TIFF"), "image/tiff"),
                "bmp": (_image("BMP"), "image/bmp"),
            }
        )

    def test_printable_formats_are_not_plain_text(self):
        """These read as text, so without a signature they would be accepted."""
        printable = {
            "rtf": (rb"{\rtf1\ansi A lease.}", "application/rtf"),
            "postscript": (b"%!PS-Adobe-3.0\nshowpage\n", "application/postscript"),
            "ar": (
                b"!<arch>\nnotes.txt/  0  0  0  644  5  `\nhello",
                "application/x-archive",
            ),
        }
        self.assert_sniffed(printable)
        for _data, mime_type in printable.values():
            self.assertNotIn(mime_type, get_allowed_mime_types())

    def test_programs_and_archives_are_named(self):
        self.assert_sniffed(
            {
                "elf": (b"\x7fELF" + bytes(100), "application/x-executable"),
                "exe": (b"MZ" + bytes(300), "application/x-msdownload"),
                "gzip": (b"\x1f\x8b\x08" + bytes(20), "application/gzip"),
                "7z": (
                    b"7z\xbc\xaf\x27\x1c" + bytes(20),
                    "application/x-7z-compressed",
                ),
                "legacy office": (
                    b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes(600),
                    "application/x-ole-storage",
                ),
            }
        )

    def test_text_and_unknown_bytes_have_no_signature(self):
        self.assert_sniffed(
            {
                "empty": (b"", None),
                "text": (b"THIS AGREEMENT is made between the parties.", None),
                "text that opens like a bitmap": (
                    b"BM Holdings, Inc. agrees as follows: the term is one year.",
                    None,
                ),
                "text that opens like a program": (
                    b"MZ Holdings, Inc. agrees as follows: the term is one year.",
                    None,
                ),
                "text that mentions a pdf header": (b"Starts with %PDF-1.7", None),
                "unknown bytes": (b"\x00\x01\x02\xff\xfe", None),
            }
        )

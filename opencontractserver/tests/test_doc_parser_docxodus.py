import io
import zipfile
from typing import cast
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.db import transaction
from django.test import TestCase
from doc_chipper.parsers.docxodus_parser import (
    DocxodusServiceParser as ChipperDocxodusParser,
)

from opencontractserver.documents.models import Document
from opencontractserver.pipeline.parsers.docxodus_parser import DocxodusServiceParser
from opencontractserver.types.dicts import OpenContractDocExport

User = get_user_model()


def make_minimal_docx() -> bytes:
    """Create a minimal valid DOCX file (ZIP with required XML entries)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '  # noqa: E501
            'Target="word/document.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body>"
            "<w:p><w:r><w:t>Hello World</w:t></w:r></w:p>"
            "</w:body>"
            "</w:document>",
        )
    return buf.getvalue()


class TestDocxodusServiceParser(TestCase):
    """Tests for the DocxodusServiceParser class."""

    def setUp(self):
        with transaction.atomic():
            self.user = User.objects.create_user(
                username="docxodus_tester", password="12345678"
            )

        self.doc = Document.objects.create(
            title="Test DOCX",
            description="Test Description",
            file_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            creator=self.user,
        )

        docx_content = make_minimal_docx()
        self.doc.pdf_file.save("test.docx", ContentFile(docx_content))

        self.sample_response = {
            "title": "Test DOCX",
            "content": "Hello World",
            "pageCount": 1,
            "pawlsFileContent": [],
            "docLabels": [],
            "labelledText": [
                {
                    "id": "ann-1",
                    "annotationLabel": "PARAGRAPH",
                    "rawText": "Hello World",
                    "page": 0,
                    "annotationJson": {"start": 0, "end": 11},
                    "structural": True,
                    "annotationType": "text",
                    "parentId": None,
                }
            ],
            "relationships": [],
        }

    def test_save_preserves_content_when_docx_includes_display_pawls(self):
        from opencontractserver.tests.test_doc_parser_warp_ingest import _sample_export

        export = ChipperDocxodusParser._normalize_response(self.sample_response)
        export["content"] = "Hello World\n"
        export["pawls_file_content"] = _sample_export()["pawls_file_content"]
        parser = DocxodusServiceParser()
        with patch(
            "opencontractserver.tasks.embeddings_task.calculate_embeddings_for_annotation_batch.delay"
        ):
            parser.save_parsed_data(
                self.user.pk, self.doc.pk, cast(OpenContractDocExport, export)
            )
        self.doc.refresh_from_db()
        with self.doc.txt_extract_file.open("r") as content:
            self.assertEqual(content.read(), "Hello World\n")

    def test_no_file_returns_none(self):
        """Test that a document with no file returns None."""
        doc_no_file = Document.objects.create(
            title="Empty Doc",
            description="No file",
            file_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            creator=self.user,
        )

        parser = DocxodusServiceParser()

        result = parser._parse_document_impl(
            user_id=self.user.id, doc_id=doc_no_file.id
        )

        self.assertIsNone(result)


class TestDocxThumbnailGenerator(TestCase):
    """Tests for the DocxThumbnailGenerator class."""

    def setUp(self):
        with transaction.atomic():
            self.user = User.objects.create_user(
                username="thumb_tester", password="12345678"
            )

    def test_extract_text_preview(self):
        """Test extraction of text from DOCX XML for thumbnail."""
        from opencontractserver.pipeline.thumbnailers.docx_thumbnailer import (
            DocxThumbnailGenerator,
        )

        docx_bytes = make_minimal_docx()
        preview = DocxThumbnailGenerator._extract_text_preview(docx_bytes)

        self.assertIsNotNone(preview)
        assert preview is not None
        self.assertIn("Hello", preview)
        self.assertIn("World", preview)

    def test_extract_embedded_thumbnail_no_thumbnail(self):
        """Test that DOCX without embedded thumbnail returns None."""
        from opencontractserver.pipeline.thumbnailers.docx_thumbnailer import (
            DocxThumbnailGenerator,
        )

        docx_bytes = make_minimal_docx()
        result = DocxThumbnailGenerator._extract_embedded_thumbnail(docx_bytes)
        self.assertIsNone(result)

    def test_extract_embedded_thumbnail_with_jpeg(self):
        """Test extraction of embedded JPEG thumbnail from DOCX."""
        from opencontractserver.pipeline.thumbnailers.docx_thumbnailer import (
            DocxThumbnailGenerator,
        )

        # Create a DOCX with an embedded thumbnail
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("[Content_Types].xml", "<Types/>")
            zf.writestr("word/document.xml", "<w:document/>")
            # Add a fake JPEG thumbnail
            fake_jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 100
            zf.writestr("docProps/thumbnail.jpeg", fake_jpeg)

        result = DocxThumbnailGenerator._extract_embedded_thumbnail(buf.getvalue())

        self.assertIsNotNone(result)
        assert result is not None
        thumb_bytes, ext = result
        self.assertEqual(ext, "jpeg")
        self.assertTrue(thumb_bytes.startswith(b"\xff\xd8"))

    def test_text_thumbnail_generation(self):
        """Test text-based thumbnail generation for DOCX."""
        from opencontractserver.pipeline.thumbnailers.docx_thumbnailer import (
            DocxThumbnailGenerator,
        )

        generator = DocxThumbnailGenerator()
        docx_bytes = make_minimal_docx()

        result = generator._generate_thumbnail_impl(
            txt_content=None,
            pdf_bytes=docx_bytes,
            height=300,
            width=300,
        )

        self.assertIsNotNone(result)
        assert result is not None
        thumb_bytes, ext = result
        self.assertEqual(ext, "png")
        self.assertGreater(len(thumb_bytes), 0)

    def test_invalid_docx_returns_none(self):
        """Test that invalid DOCX bytes don't crash the thumbnail generator."""
        from opencontractserver.pipeline.thumbnailers.docx_thumbnailer import (
            DocxThumbnailGenerator,
        )

        result = DocxThumbnailGenerator._extract_embedded_thumbnail(b"not a valid docx")
        self.assertIsNone(result)

        preview = DocxThumbnailGenerator._extract_text_preview(b"not a valid docx")
        self.assertIsNone(preview)

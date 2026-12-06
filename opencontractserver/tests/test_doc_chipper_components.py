"""The converter, thumbnailers and enricher that run on Doc Chipper.

``test_doc_chipper_adapters.py`` pins the adapter seam for parsers. These pin
it for the other component families: Doc Chipper is given the stored settings
and not the process environment, its output is what OpenContracts persists,
and a conversion failure reaches the Celery task as the error type it retries
on.
"""

from __future__ import annotations

import inspect
import io
import os
import zipfile
from typing import Any, cast
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import TestCase
from doc_chipper.converters.gotenberg_converter import (
    GotenbergFileConverter as ChipperGotenbergFileConverter,
)
from doc_chipper.core.exceptions import FileConversionError as ChipperConversionError
from doc_chipper.enrichers.pdf_outline_enricher import (
    PdfOutlineEnricher as ChipperPdfOutlineEnricher,
)
from PIL import Image
from requests.exceptions import Timeout

from opencontractserver.constants.annotations import OC_SECTION_LABEL
from opencontractserver.constants.document_processing import (
    DOCX_MIME_TYPE,
    PDF_MIME_TYPE,
)
from opencontractserver.documents.models import Document, PipelineSettings
from opencontractserver.pipeline.base.doc_chipper import (
    DocChipperAdapter,
    DocChipperThumbnailGenerator,
)
from opencontractserver.pipeline.base.exceptions import FileConversionError
from opencontractserver.pipeline.enrichers.pdf_outline_enricher import (
    PdfOutlineEnricher,
)
from opencontractserver.pipeline.file_converters.gotenberg_converter import (
    GotenbergFileConverter,
)
from opencontractserver.pipeline.registry import (
    get_all_enrichers_cached,
    get_all_file_converters_cached,
    get_all_thumbnailers_cached,
)
from opencontractserver.pipeline.thumbnailers.docx_thumbnailer import (
    DocxThumbnailGenerator,
)
from opencontractserver.pipeline.thumbnailers.pdf_thumbnailer import (
    PdfThumbnailGenerator,
)
from opencontractserver.pipeline.thumbnailers.text_thumbnailer import (
    TextThumbnailGenerator,
)
from opencontractserver.pipeline.utils import run_enrichers
from opencontractserver.tests.fixtures.pdf_generator import create_pdf_with_outline
from opencontractserver.tests.helpers import make_test_pdf
from opencontractserver.types.dicts import OpenContractDocExport

User = get_user_model()

GOTENBERG_PATH = (
    "opencontractserver.pipeline.file_converters.gotenberg_converter."
    "GotenbergFileConverter"
)
PDF_THUMBNAILER_PATH = (
    "opencontractserver.pipeline.thumbnailers.pdf_thumbnailer.PdfThumbnailGenerator"
)
OUTLINE_ENRICHER_PATH = (
    "opencontractserver.pipeline.enrichers.pdf_outline_enricher.PdfOutlineEnricher"
)
CONVERTED_PDF = b"%PDF-1.4 converted"


def _names(definitions: Any) -> set[str]:
    return {definition.class_name.rsplit(".", 1)[-1] for definition in definitions}


def _docx(text: str) -> bytes:
    """A DOCX holding one paragraph and no embedded thumbnail."""
    body = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/'
        'wordprocessingml/2006/main"><w:body><w:p><w:r>'
        f"<w:t>{text}</w:t></w:r></w:p></w:body></w:document>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", body)
    return buffer.getvalue()


class _ComponentTestCase(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="chipper", password="12345678")
        self.addCleanup(PipelineSettings.clear_cache)

    def _store(self, class_path: str, component_settings: dict[str, Any]) -> None:
        settings_obj = PipelineSettings.get_instance(use_cache=False)
        settings_obj.component_settings = {class_path: component_settings}
        settings_obj.save()
        PipelineSettings.clear_cache()

    def _document(self, **fields: Any) -> Document:
        # backend_lock keeps the upload signal from starting ingestion.
        return Document.objects.create(
            creator=self.user, title="MSA", backend_lock=True, **fields
        )

    def _icon(self, document: Document) -> Image.Image:
        document.refresh_from_db()
        with document.icon.open("rb") as icon:
            return Image.open(io.BytesIO(icon.read()))


class AdapterRegistryTests(TestCase):
    def test_adapter_bases_are_abstract_and_left_out_of_the_registry(self) -> None:
        for base in (DocChipperAdapter, DocChipperThumbnailGenerator):
            with self.subTest(base=base.__name__):
                self.assertTrue(inspect.isabstract(base))

        self.assertEqual(
            _names(get_all_thumbnailers_cached()),
            {
                "PdfThumbnailGenerator",
                "TextThumbnailGenerator",
                "DocxThumbnailGenerator",
            },
        )
        self.assertEqual(
            _names(get_all_file_converters_cached()), {"GotenbergFileConverter"}
        )
        self.assertEqual(_names(get_all_enrichers_cached()), {"PdfOutlineEnricher"})

    def test_each_component_names_its_doc_chipper_counterpart(self) -> None:
        for component in (
            GotenbergFileConverter,
            PdfThumbnailGenerator,
            TextThumbnailGenerator,
            DocxThumbnailGenerator,
            PdfOutlineEnricher,
        ):
            with self.subTest(component=component.__name__):
                self.assertTrue(issubclass(component, DocChipperAdapter))
                self.assertEqual(
                    cast(Any, component).chipper_class.__name__, component.__name__
                )


class GotenbergAdapterTests(_ComponentTestCase):
    def test_stored_settings_reach_gotenberg_and_the_environment_does_not(
        self,
    ) -> None:
        self._store(
            GOTENBERG_PATH,
            {"service_url": "http://gotenberg.test:3000", "request_timeout": 17},
        )
        response = MagicMock(content=CONVERTED_PDF)

        with patch.dict(
            os.environ,
            {
                "GOTENBERG_SERVICE_URL": "http://from-the-environment.invalid",
                "GOTENBERG_CONVERTER_TIMEOUT": "999",
            },
        ), patch("requests.post", return_value=response) as post:
            converted = GotenbergFileConverter().convert_to_pdf(
                b"legacy word bytes", "msa.doc"
            )

        self.assertEqual(converted, CONVERTED_PDF)
        (url,), kwargs = post.call_args
        self.assertEqual(url, "http://gotenberg.test:3000/forms/libreoffice/convert")
        self.assertEqual(kwargs["timeout"], 17)
        self.assertEqual(kwargs["files"], {"files": ("msa.doc", b"legacy word bytes")})

    def test_a_doc_chipper_failure_is_the_error_the_conversion_task_retries_on(
        self,
    ) -> None:
        converter = GotenbergFileConverter()

        with patch("requests.post", side_effect=Timeout("timed out")):
            with self.assertRaises(FileConversionError) as busy:
                converter.convert_to_pdf(b"x", "msa.doc")
        self.assertIs(busy.exception.is_transient, True)
        self.assertIsInstance(busy.exception.__cause__, ChipperConversionError)

        with patch("requests.post", return_value=MagicMock(content=b"<html>")):
            with self.assertRaises(FileConversionError) as misrouted:
                converter.convert_to_pdf(b"x", "msa.doc")
        self.assertIs(misrouted.exception.is_transient, False)
        self.assertEqual(str(misrouted.exception), str(misrouted.exception.__cause__))

    def test_supported_extensions_are_doc_chippers(self) -> None:
        self.assertIs(
            GotenbergFileConverter.supported_extensions,
            ChipperGotenbergFileConverter.supported_extensions,
        )


class ThumbnailAdapterTests(_ComponentTestCase):
    def test_pdf_thumbnail_is_stored_at_the_configured_size(self) -> None:
        self._store(PDF_THUMBNAILER_PATH, {"height": 120, "width": 90})
        document = self._document(
            file_type=PDF_MIME_TYPE,
            pdf_file=ContentFile(make_test_pdf(1), name="msa.pdf"),
        )

        self.assertIsNotNone(PdfThumbnailGenerator().generate_thumbnail(document.id))

        self.assertEqual(self._icon(document).size, (90, 120))

    def test_text_thumbnail_is_rendered_from_the_extracted_text(self) -> None:
        document = self._document(
            file_type="text/plain",
            txt_extract_file=ContentFile(b"MASTER SERVICES AGREEMENT", name="msa.txt"),
        )

        thumbnail = TextThumbnailGenerator().generate_thumbnail(
            document.id, height=100, width=150
        )

        self.assertIsNotNone(thumbnail)
        self.assertEqual(self._icon(document).size, (150, 100))

    def test_docx_thumbnail_falls_back_to_the_documents_text(self) -> None:
        document = self._document(
            file_type=DOCX_MIME_TYPE,
            pdf_file=ContentFile(_docx("MASTER SERVICES AGREEMENT"), name="msa.docx"),
        )

        self.assertIsNotNone(DocxThumbnailGenerator().generate_thumbnail(document.id))

        self.assertEqual(self._icon(document).format, "PNG")

    def test_a_document_with_nothing_to_render_gets_no_thumbnail(self) -> None:
        document = self._document(file_type=PDF_MIME_TYPE)

        for generator in (PdfThumbnailGenerator, TextThumbnailGenerator):
            with self.subTest(generator=generator.__name__):
                self.assertIsNone(generator().generate_thumbnail(document.id))

        document.refresh_from_db()
        self.assertFalse(document.icon)


class PdfOutlineEnricherAdapterTests(_ComponentTestCase):
    def _bookmarked(self) -> tuple[Document, OpenContractDocExport]:
        titles = ["Definitions", "Term", "Fees"]
        pdf = create_pdf_with_outline(
            pages=[{"lines": [title]} for title in titles],
            outline=[
                {"title": title, "page": page, "level": 0}
                for page, title in enumerate(titles)
            ],
        )
        document = self._document(
            file_type=PDF_MIME_TYPE, pdf_file=ContentFile(pdf, name="msa.pdf")
        )
        export = {
            "pawls_file_content": [
                {
                    "page": {"width": 612.0, "height": 792.0, "index": page},
                    "tokens": [
                        {
                            "x": 72.0,
                            "y": 700.0,
                            "width": 60.0,
                            "height": 12.0,
                            "text": title,
                        }
                    ],
                }
                for page, title in enumerate(titles)
            ],
            "labelled_text": [],
        }
        return document, cast(OpenContractDocExport, export)

    @staticmethod
    def _sections(export: OpenContractDocExport) -> list[str]:
        return [
            annotation["rawText"]
            for annotation in export["labelled_text"]
            if annotation["annotationLabel"] == OC_SECTION_LABEL
        ]

    def test_bookmarks_in_the_stored_pdf_become_sections(self) -> None:
        document, export = self._bookmarked()

        enriched = PdfOutlineEnricher().enrich_document(
            self.user.id, document.id, export
        )

        self.assertEqual(self._sections(enriched), ["Definitions", "Term", "Fees"])

    def test_stored_settings_limit_the_sections(self) -> None:
        self._store(OUTLINE_ENRICHER_PATH, {"max_entries": 2})
        document, export = self._bookmarked()

        enriched = run_enrichers(
            [OUTLINE_ENRICHER_PATH], self.user.id, document.id, export
        )

        self.assertEqual(self._sections(enriched), ["Definitions", "Term"])

    def test_a_doc_chipper_failure_leaves_the_parsers_export_untouched(self) -> None:
        document, export = self._bookmarked()

        with patch.object(
            ChipperPdfOutlineEnricher,
            "_enrich_document_impl",
            side_effect=RuntimeError("outline unreadable"),
        ):
            enriched = run_enrichers(
                [OUTLINE_ENRICHER_PATH], self.user.id, document.id, export
            )

        self.assertIs(enriched, export)
        self.assertEqual(self._sections(enriched), [])

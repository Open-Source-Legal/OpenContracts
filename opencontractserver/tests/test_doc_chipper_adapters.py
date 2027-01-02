"""In-tree parsers that run on Doc Chipper keep OpenContracts' contract.

An adapter (``pipeline/base/doc_chipper.py``) reads the document from storage,
hands Doc Chipper the resolved settings and translates its errors. These tests
pin that seam: what Doc Chipper is given, what comes back, and how a failure
reaches ``ingest_doc``.
"""

from __future__ import annotations

import base64
import io
import os
from dataclasses import dataclass, field
from functools import partial
from typing import Any, cast
from unittest.mock import Mock, patch

import doc_chipper.utils.pdf_token_extraction as chipper_images
import httpx
import requests
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.test import SimpleTestCase, TestCase
from django.test.utils import override_settings
from doc_chipper.core.document import DocumentInput
from doc_chipper.core.exceptions import DocChipperError
from doc_chipper.core.exceptions import DocumentParsingError as ChipperParsingError
from doc_chipper.core.parser import BaseParser as ChipperBaseParser
from doc_chipper.core.settings_schema import PipelineSetting as ChipperSetting
from doc_chipper.core.settings_schema import SettingType as ChipperSettingType
from doc_chipper.parsers.oc_text_parser import TxtParser as ChipperTxtParser
from doc_chipper.parsers.text_chunkers import (
    PARAGRAPH_CHUNK_LABEL,
    SLIDING_WINDOW_CHUNK_LABEL,
)
from doc_chipper.parsers.warp_ingest_parser import WARP_INGEST_API_KEY_HEADER
from doc_chipper.utils.image_store import get_image_store
from llama_cloud import LlamaCloud
from pypdf import PdfWriter

from opencontractserver.documents.models import (
    Document,
    DocumentProcessingStatus,
    PipelineSettings,
)
from opencontractserver.pipeline.base.doc_chipper import (
    DocChipperParser,
    StorageImageStore,
    configure_doc_chipper,
    doc_chipper_errors,
    document_input,
)
from opencontractserver.pipeline.base.exceptions import DocumentParsingError
from opencontractserver.pipeline.base.file_types import FileTypeEnum
from opencontractserver.pipeline.base.settings_schema import (
    PipelineSetting,
    SettingType,
)
from opencontractserver.pipeline.parsers.docxodus_parser import DocxodusServiceParser
from opencontractserver.pipeline.parsers.llamaparse_parser import LlamaParseParser
from opencontractserver.pipeline.parsers.oc_markdown_parser import MarkdownParser
from opencontractserver.pipeline.parsers.oc_text_parser import TxtParser
from opencontractserver.pipeline.parsers.warp_ingest_parser import WarpIngestParser
from opencontractserver.tasks.doc_tasks import ingest_doc
from opencontractserver.tests.fixtures.pdf_generator import create_pdf_with_image
from opencontractserver.tests.test_doc_parser_warp_ingest import (
    _sample_response as warp_response,
)
from opencontractserver.types.dicts import OpenContractDocExport
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.pawls_images import load_pawls_data
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

User = get_user_model()

TXT_PARSER_PATH = "opencontractserver.pipeline.parsers.oc_text_parser.TxtParser"
DOCXODUS_PATH = (
    "opencontractserver.pipeline.parsers.docxodus_parser.DocxodusServiceParser"
)
WARP_PATH = "opencontractserver.pipeline.parsers.warp_ingest_parser.WarpIngestParser"
LLAMAPARSE_PATH = (
    "opencontractserver.pipeline.parsers.llamaparse_parser.LlamaParseParser"
)
WARP_SETTINGS = {"service_url": "http://warp.test/api/parse"}
PDF_MIME = "application/pdf"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
TEXT = (
    "MASTER SERVICES AGREEMENT\n\n"
    "1. Term. This Agreement begins on the Effective Date and continues for "
    "three years.\n\n"
    "2. Fees. Customer shall pay the fees in Exhibit A within thirty days of "
    "invoice.\n"
)
PARAGRAPH = [{"name": "paragraph"}]
SLIDING_WINDOW = [{"name": "sliding_window", "window_size": 80, "overlap": 20}]


class _RecordingChipperParser(ChipperBaseParser):
    """A Doc Chipper parser that records how the adapter drove it."""

    constructed: list[dict[str, Any]] = []
    parsed: list[tuple[DocumentInput, dict[str, Any]]] = []

    @dataclass
    class Settings:
        mode: str = field(
            default="fast",
            metadata={
                "pipeline_setting": ChipperSetting(
                    setting_type=ChipperSettingType.OPTIONAL,
                    description="Parse mode",
                    env_var="RECORDING_PARSER_MODE",
                )
            },
        )

    def __init__(self, **kwargs: Any) -> None:
        type(self).constructed.append(kwargs)
        super().__init__(**kwargs)

    def _parse_document_impl(
        self, document: DocumentInput, **all_kwargs: Any
    ) -> OpenContractDocExport | None:
        type(self).parsed.append((document, all_kwargs))
        return {
            "title": document.title,
            "content": document.text(),
            "description": document.description,
            "pawls_file_content": [],
            "page_count": 1,
            "doc_labels": [],
            "labelled_text": [],
        }


class _RecordingParser(DocChipperParser):
    """An in-tree adapter over :class:`_RecordingChipperParser`."""

    title = "Recording Parser"
    supported_file_types = [FileTypeEnum.TXT]
    chipper_class = _RecordingChipperParser

    @dataclass
    class Settings:
        mode: str = field(
            default="fast",
            metadata={
                "pipeline_setting": PipelineSetting(
                    setting_type=SettingType.OPTIONAL, description="Parse mode"
                )
            },
        )

    def _parse_document_impl(
        self, user_id: int, doc_id: int, **all_kwargs: Any
    ) -> OpenContractDocExport | None:
        document = Document(pk=doc_id, title="MSA", description="Master agreement")
        return self.parse_with_doc_chipper(
            document_input(
                document, b"body", filename="msa.txt", mime_type="text/plain"
            ),
            **all_kwargs,
        )


class DocChipperParserTests(SimpleTestCase):
    """The seam every adapter shares, driven through a recording parser."""

    def setUp(self) -> None:
        _RecordingChipperParser.constructed = []
        _RecordingChipperParser.parsed = []

    def test_resolved_settings_reach_doc_chipper_without_the_environment(self) -> None:
        parser = _RecordingParser(component_settings={"mode": "thorough"})
        # The variable Doc Chipper would read for ``mode`` must not take part.
        with patch.dict(os.environ, {"RECORDING_PARSER_MODE": "from-environment"}):
            parser.parse_document(user_id=1, doc_id=7)

        self.assertEqual(
            _RecordingChipperParser.constructed,
            [{"component_settings": {"mode": "thorough"}, "environ": {}}],
        )

    def test_unset_settings_fall_back_to_defaults_not_the_environment(self) -> None:
        parser = _RecordingParser(component_settings={})
        with patch.dict(os.environ, {"RECORDING_PARSER_MODE": "from-environment"}):
            chipper = parser.doc_chipper_component()

        self.assertEqual(chipper.settings.mode, "fast")

    def test_stored_settings_win_over_call_kwargs(self) -> None:
        """``BaseParser.parse_document`` lets settings win (issue #2115); Doc
        Chipper lets call kwargs win. The adapter must keep the former."""
        parser = _RecordingParser(component_settings={"mode": "thorough"})
        parser.parse_document(user_id=1, doc_id=7, mode="from-kwargs", extra="kept")

        _, kwargs = _RecordingChipperParser.parsed[0]
        self.assertEqual(kwargs, {"mode": "thorough", "extra": "kept"})

    def test_document_maps_onto_document_input(self) -> None:
        export = _RecordingParser(component_settings={}).parse_document(1, 7)

        document, _ = _RecordingChipperParser.parsed[0]
        self.assertEqual(
            document,
            DocumentInput(
                data=b"body",
                filename="msa.txt",
                mime_type="text/plain",
                title="MSA",
                description="Master agreement",
                document_id="7",
            ),
        )
        assert export is not None
        self.assertEqual(export["title"], "MSA")
        self.assertEqual(export["content"], "body")

    def test_errors_keep_their_message_and_retry_classification(self) -> None:
        for is_transient in (True, False):
            with self.subTest(is_transient=is_transient):
                with self.assertRaises(DocumentParsingError) as raised:
                    with doc_chipper_errors():
                        raise ChipperParsingError(
                            "Docling returned 503", is_transient=is_transient
                        )
                self.assertEqual(str(raised.exception), "Docling returned 503")
                self.assertIs(raised.exception.is_transient, is_transient)
                self.assertIsInstance(raised.exception.__cause__, ChipperParsingError)

    def test_every_doc_chipper_error_is_translated(self) -> None:
        with self.assertRaises(DocumentParsingError) as raised:
            with doc_chipper_errors():
                raise DocChipperError("unreadable", is_transient=False)
        self.assertFalse(raised.exception.is_transient)

    def test_diagnostics_are_logged(self) -> None:
        """An export cannot say that a page is missing from it; the log does."""

        def parse(chipper: ChipperBaseParser, *args: Any, **kwargs: Any) -> Any:
            chipper.report("partial", "page failed", page=1)
            return {}

        with (
            patch.object(_RecordingChipperParser, "_parse_document_impl", parse),
            self.assertLogs("opencontractserver.pipeline.base.doc_chipper") as logs,
        ):
            _RecordingParser().parse_with_doc_chipper(
                DocumentInput(
                    data=b"x",
                    filename="a.txt",
                    mime_type="text/plain",
                    document_id="7",
                )
            )

        self.assertEqual(len(logs.output), 1)
        for part in ("document 7", "page 2", "partial", "page failed"):
            self.assertIn(part, logs.output[0])

    def test_other_exceptions_pass_through(self) -> None:
        with self.assertRaises(TypeError):
            with doc_chipper_errors():
                raise TypeError("chunkers kwarg must be a list")


class TxtParserAdapterTests(SimpleTestCase):
    def test_parse_text_chunks_with_the_configured_strategy(self) -> None:
        export = TxtParser(component_settings={"chunkers": PARAGRAPH}).parse_text(
            TEXT, title="msa.txt", description="Master agreement"
        )

        self.assertEqual(export["title"], "msa.txt")
        self.assertEqual(export["description"], "Master agreement")
        self.assertEqual(export["content"], TEXT)
        self.assertEqual(
            [annotation["rawText"] for annotation in export["labelled_text"]],
            [paragraph for paragraph in TEXT.strip().split("\n\n")],
        )
        for annotation in export["labelled_text"]:
            self.assertEqual(annotation["annotationLabel"], PARAGRAPH_CHUNK_LABEL)
            span = cast(dict[str, int], annotation["annotation_json"])
            self.assertEqual(TEXT[span["start"] : span["end"]], annotation["rawText"])

    def test_call_time_chunkers_apply_when_none_are_stored(self) -> None:
        export = TxtParser(component_settings={}).parse_text(
            TEXT, chunkers=SLIDING_WINDOW
        )

        labels = {a["annotationLabel"] for a in export["labelled_text"]}
        self.assertEqual(labels, {SLIDING_WINDOW_CHUNK_LABEL})

    def test_resolve_chunkers_is_doc_chippers(self) -> None:
        """The remote ingest worker validates its recipes through this."""
        parser = TxtParser(component_settings={"chunkers": PARAGRAPH})

        self.assertEqual(
            [type(chunker).__name__ for chunker in parser._resolve_chunkers()],
            ["ParagraphChunker"],
        )
        with self.assertRaises(ValueError):
            TxtParser(
                component_settings={"chunkers": [{"name": "no-such-strategy"}]}
            )._resolve_chunkers()

    def test_parse_failure_is_an_opencontracts_error(self) -> None:
        with patch.object(
            ChipperTxtParser,
            "parse_text",
            side_effect=ChipperParsingError("bad text", is_transient=False),
        ):
            with self.assertRaises(DocumentParsingError) as raised:
                TxtParser(component_settings={}).parse_text(TEXT)

        self.assertFalse(raised.exception.is_transient)


class _IngestTestCase(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="chipper", password="12345678")
        self.addCleanup(PipelineSettings.clear_cache)

    def _document(self, file_type: str, text: str, name: str) -> Document:
        return self._create(
            file_type, txt_extract_file=ContentFile(text.encode(), name=name)
        )

    def _source_document(self, file_type: str, data: bytes, name: str) -> Document:
        """A document whose uploaded source file is ``data``."""
        return self._create(file_type, pdf_file=ContentFile(data, name=name))

    def _create(self, file_type: str, **files: ContentFile) -> Document:
        document = Document.objects.create(
            creator=self.user,
            title="MSA",
            description="Master agreement",
            file_type=file_type,
            backend_lock=True,
            **files,
        )
        set_permissions_for_obj_to_user(self.user, document, [PermissionTypes.CRUD])
        return document

    def _store(
        self,
        component_settings: dict[str, dict[str, Any]],
        preferred_parsers: dict[str, str] | None = None,
    ) -> None:
        settings_obj = PipelineSettings.get_instance(use_cache=False)
        settings_obj.component_settings = component_settings
        if preferred_parsers is not None:
            settings_obj.preferred_parsers = preferred_parsers
        settings_obj.save()
        PipelineSettings.clear_cache()


class TxtParserIngestTests(_IngestTestCase):
    """``ingest_doc`` → adapter → Doc Chipper → ``save_parsed_data``."""

    def setUp(self) -> None:
        super().setUp()
        self.document = self._document("text/plain", TEXT, "msa.txt")

    def _store_chunkers(self, chunkers: list[dict[str, Any]]) -> None:
        self._store({TXT_PARSER_PATH: {"chunkers": chunkers}})

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    def test_stored_chunkers_shape_the_persisted_annotations(self) -> None:
        self._store_chunkers(PARAGRAPH)

        result = ingest_doc.si(user_id=self.user.id, doc_id=self.document.id).apply()

        self.assertEqual(result.get()["status"], "success")
        self.document.refresh_from_db()
        assert self.document.structural_annotation_set is not None
        annotations = list(
            self.document.structural_annotation_set.structural_annotations.order_by(
                "json__start"
            )
        )
        self.assertEqual(
            [annotation.raw_text for annotation in annotations],
            TEXT.strip().split("\n\n"),
        )
        for annotation in annotations:
            assert annotation.annotation_label is not None
            self.assertEqual(annotation.annotation_label.text, PARAGRAPH_CHUNK_LABEL)
            self.assertEqual(annotation.annotation_type, "SPAN_LABEL")
            self.assertTrue(annotation.structural)

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    def test_a_permanent_doc_chipper_failure_fails_the_document(self) -> None:
        """Untranslated, the error would fall into ``ingest_doc``'s generic
        branch and be retried as transient."""
        self._store_chunkers(PARAGRAPH)

        with patch.object(
            ChipperTxtParser,
            "parse_text",
            side_effect=ChipperParsingError("undecodable", is_transient=False),
        ) as parse_text:
            ingest_doc.si(user_id=self.user.id, doc_id=self.document.id).apply()

        self.assertEqual(parse_text.call_count, 1)
        self.document.refresh_from_db()
        self.assertEqual(
            self.document.processing_status, DocumentProcessingStatus.FAILED
        )
        self.assertIn("undecodable", self.document.processing_error)


class MarkdownParserAdapterTests(_IngestTestCase):
    def test_document_fields_reach_the_export(self) -> None:
        document = self._document("text/markdown", "# Title\n\nBody.\n", "readme.md")

        export = MarkdownParser(component_settings={}).parse_document(
            self.user.id, document.id
        )

        self.assertEqual(
            export,
            {
                "title": "MSA",
                "content": "# Title\n\nBody.\n",
                "description": "Master agreement",
                "pawls_file_content": [],
                "page_count": 1,
                "doc_labels": [],
                "labelled_text": [],
            },
        )


def _pdf() -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def _docxodus_response() -> dict[str, Any]:
    """What the Docxodus service returns: camelCase, character-offset spans."""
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


def _service(payload: dict[str, Any]) -> Any:
    """Stub the parser service: every ``requests.post`` answers ``payload``."""
    response = Mock(status_code=200, text="ok")
    response.json.return_value = payload
    response.raise_for_status.return_value = None
    return patch("requests.post", return_value=response)


def _http_error(status_code: int) -> requests.exceptions.RequestException:
    error = requests.exceptions.RequestException(f"HTTP {status_code}")
    error.response = Mock(status_code=status_code, text="service said no")
    return error


class ServiceParserAdapterTests(SimpleTestCase):
    """Docxodus and Warp-Ingest: the request Doc Chipper sends for us."""

    def test_docxodus_request_carries_settings_title_and_bytes(self) -> None:
        parser = DocxodusServiceParser(
            component_settings={
                "service_url": "http://docxodus.test/parse",
                "request_timeout": 7,
            }
        )
        with _service(_docxodus_response()) as post:
            export = parser.parse_docx_bytes(b"docx bytes", title="msa.docx")

        self.assertEqual(post.call_args.args, ("http://docxodus.test/parse",))
        self.assertEqual(post.call_args.kwargs["timeout"], 7)
        sent = post.call_args.kwargs["json"]
        self.assertEqual(sent["filename"], "msa.docx")
        self.assertEqual(base64.b64decode(sent["docx_base64"]), b"docx bytes")
        self.assertEqual(export["content"], "Term. Fees.")
        self.assertEqual(export["labelled_text"][0]["annotation_type"], "SPAN_LABEL")
        self.assertEqual(
            export["labelled_text"][0]["annotation_json"], {"start": 0, "end": 5}
        )

    def test_warp_request_carries_settings_title_and_bytes(self) -> None:
        pdf = _pdf()
        parser = WarpIngestParser(
            component_settings={
                "service_url": "http://warp.test/api/parse",
                "api_key": "worker-key",
                "apply_ocr": True,
                "request_timeout": 9,
            }
        )
        with _service(warp_response()) as post:
            export = parser.parse_pdf_bytes(pdf, title="msa")

        self.assertEqual(post.call_args.args, ("http://warp.test/api/parse",))
        kwargs = post.call_args.kwargs
        self.assertEqual(kwargs["timeout"], 9)
        self.assertEqual(kwargs["headers"][WARP_INGEST_API_KEY_HEADER], "worker-key")
        self.assertEqual(kwargs["params"]["apply_ocr"], "true")
        self.assertEqual(kwargs["files"]["file"], ("msa.pdf", pdf, PDF_MIME))
        self.assertEqual(export["page_count"], 1)
        self.assertEqual(len(export["labelled_text"]), 1)

    def test_untitled_uploads_are_named_after_the_document_id(self) -> None:
        settings = {"service_url": "http://parser.test/parse"}
        with _service(_docxodus_response()) as post:
            DocxodusServiceParser(component_settings=settings).parse_docx_bytes(
                b"docx bytes", doc_id=7
            )
        self.assertEqual(post.call_args.kwargs["json"]["filename"], "doc_7.docx")

        with _service(warp_response()) as post:
            WarpIngestParser(component_settings=settings).parse_pdf_bytes(
                _pdf(), doc_id=7
            )
        self.assertEqual(post.call_args.kwargs["files"]["file"][0], "doc_7.pdf")

    def test_service_failures_keep_their_retry_classification(self) -> None:
        settings = {"service_url": "http://parser.test/parse"}
        parses = {
            "docxodus": lambda: DocxodusServiceParser(
                component_settings=settings
            ).parse_docx_bytes(b"docx bytes"),
            "warp": lambda: WarpIngestParser(
                component_settings=settings
            ).parse_pdf_bytes(_pdf()),
        }
        failures = [
            (requests.exceptions.Timeout("slow"), True),
            (_http_error(429), True),
            (_http_error(503), True),
            (_http_error(400), False),
        ]
        for name, parse in parses.items():
            for failure, is_transient in failures:
                with self.subTest(parser=name, failure=str(failure)):
                    with patch("requests.post", side_effect=failure):
                        with self.assertRaises(DocumentParsingError) as raised:
                            parse()
                    self.assertIs(raised.exception.is_transient, is_transient)


class ServiceParserIngestTests(_IngestTestCase):
    """``ingest_doc`` → storage read → Doc Chipper → ``save_parsed_data``."""

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    def test_docx_ingest_persists_the_services_spans(self) -> None:
        document = self._source_document(DOCX_MIME, b"docx bytes", "msa.docx")
        self._store({DOCXODUS_PATH: {"service_url": "http://docxodus.test/parse"}})

        with _service(_docxodus_response()) as post:
            result = ingest_doc.si(user_id=self.user.id, doc_id=document.id).apply()

        self.assertEqual(result.get()["status"], "success")
        self.assertEqual(post.call_args.args, ("http://docxodus.test/parse",))
        sent = post.call_args.kwargs["json"]
        self.assertEqual(sent["filename"], "MSA")
        self.assertEqual(base64.b64decode(sent["docx_base64"]), b"docx bytes")

        document.refresh_from_db()
        assert document.structural_annotation_set is not None
        (annotation,) = document.structural_annotation_set.structural_annotations.all()
        self.assertEqual(annotation.raw_text, "Term.")
        self.assertEqual(annotation.annotation_type, "SPAN_LABEL")
        self.assertEqual(annotation.json, {"start": 0, "end": 5})

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    def test_pdf_ingest_through_warp_persists_the_services_tokens(self) -> None:
        pdf = _pdf()
        document = self._source_document(PDF_MIME, pdf, "msa.pdf")
        self._store(
            {WARP_PATH: WARP_SETTINGS},
            preferred_parsers={PDF_MIME: WARP_PATH},
        )

        with _service(warp_response()) as post:
            result = ingest_doc.si(user_id=self.user.id, doc_id=document.id).apply()

        self.assertEqual(result.get()["status"], "success")
        self.assertEqual(post.call_args.args, ("http://warp.test/api/parse",))
        self.assertEqual(
            post.call_args.kwargs["files"]["file"], ("MSA.pdf", pdf, PDF_MIME)
        )

        document.refresh_from_db()
        self.assertEqual(document.page_count, 1)
        assert document.structural_annotation_set is not None
        (annotation,) = document.structural_annotation_set.structural_annotations.all()
        self.assertEqual(annotation.raw_text, "Sample document content")
        self.assertEqual(annotation.annotation_type, "TOKEN_LABEL")

    def test_a_pdf_with_no_stored_file_fails_permanently(self) -> None:
        document = self._create(PDF_MIME)

        with self.assertRaises(DocumentParsingError) as raised:
            WarpIngestParser(component_settings=WARP_SETTINGS).parse_document(
                self.user.id, document.id
            )

        self.assertFalse(raised.exception.is_transient)

    def test_an_oversized_pdf_is_rejected_before_it_is_read(self) -> None:
        """Warp-Ingest takes the whole file in one request, so the size limit
        is checked on storage metadata before any bytes are buffered."""
        document = self._source_document(PDF_MIME, _pdf(), "msa.pdf")
        parser = WarpIngestParser(
            component_settings={**WARP_SETTINGS, "max_file_size_mb": 1}
        )
        storage = (
            "opencontractserver.pipeline.parsers.warp_ingest_parser.default_storage"
        )

        with (
            patch(f"{storage}.size", return_value=2 * 1024 * 1024),
            patch(f"{storage}.open") as open_file,
            patch("requests.post") as post,
        ):
            with self.assertRaises(DocumentParsingError) as raised:
                parser.parse_document(self.user.id, document.id)

        self.assertFalse(raised.exception.is_transient)
        self.assertIn("exceeding the 1 MB Warp-Ingest limit", str(raised.exception))
        open_file.assert_not_called()
        post.assert_not_called()

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    def test_a_rejected_request_fails_the_document_without_a_retry(self) -> None:
        document = self._source_document(DOCX_MIME, b"docx bytes", "msa.docx")
        self._store({DOCXODUS_PATH: {"service_url": "http://docxodus.test/parse"}})

        with patch("requests.post", side_effect=_http_error(400)) as post:
            ingest_doc.si(user_id=self.user.id, doc_id=document.id).apply()

        self.assertEqual(post.call_count, 1)
        document.refresh_from_db()
        self.assertEqual(document.processing_status, DocumentProcessingStatus.FAILED)


class HostConfigurationTests(SimpleTestCase):
    """What ``DocumentsConfig.ready`` hands Doc Chipper: storage and limits."""

    def setUp(self) -> None:
        self.addCleanup(configure_doc_chipper)

    def test_startup_registers_default_storage_and_the_configured_limits(self) -> None:
        self.assertIsInstance(get_image_store(), StorageImageStore)
        self.assertEqual(
            (
                chipper_images.MAX_IMAGE_SIZE_BYTES,
                chipper_images.MAX_TOTAL_IMAGES_SIZE_BYTES,
                chipper_images.IMAGE_EXTRACTION_GC_INTERVAL_PAGES,
            ),
            (
                settings.MAX_IMAGE_SIZE_BYTES,
                settings.MAX_TOTAL_IMAGES_SIZE_BYTES,
                settings.IMAGE_EXTRACTION_GC_INTERVAL_PAGES,
            ),
        )

    def test_limits_follow_django_settings(self) -> None:
        with override_settings(
            MAX_IMAGE_SIZE_BYTES=123,
            MAX_TOTAL_IMAGES_SIZE_BYTES=456,
            IMAGE_EXTRACTION_GC_INTERVAL_PAGES=0,
        ):
            configure_doc_chipper()

            self.assertEqual(chipper_images.MAX_IMAGE_SIZE_BYTES, 123)
            self.assertEqual(chipper_images.MAX_TOTAL_IMAGES_SIZE_BYTES, 456)
            self.assertEqual(chipper_images.IMAGE_EXTRACTION_GC_INTERVAL_PAGES, 0)

    def test_extracted_images_are_stored_not_inlined(self) -> None:
        pdf = create_pdf_with_image()

        images_by_page = chipper_images.extract_images_from_pdf(
            pdf, storage_path="documents/doc-chipper-test/images"
        )

        (token,) = (token for tokens in images_by_page.values() for token in tokens)
        self.addCleanup(default_storage.delete, token["image_path"])
        self.assertNotIn("base64_data", token)
        self.assertTrue(
            token["image_path"].startswith("documents/doc-chipper-test/images/page_0_")
        )
        with default_storage.open(token["image_path"], "rb") as stored:
            stored_bytes = stored.read()
        self.assertTrue(stored_bytes)
        self.assertEqual(StorageImageStore().load(token["image_path"]), stored_bytes)

    def test_an_image_over_the_configured_limit_is_not_extracted(self) -> None:
        """The limits must bind extraction, not merely be recorded."""
        pdf = create_pdf_with_image()
        storage_path = "documents/doc-chipper-limit-test/images"
        self.addCleanup(self._delete_stored_images, storage_path)

        with override_settings(MAX_IMAGE_SIZE_BYTES=1):
            configure_doc_chipper()
            over_limit = chipper_images.extract_images_from_pdf(
                pdf, storage_path=storage_path
            )
        configure_doc_chipper()
        within_limit = chipper_images.extract_images_from_pdf(
            pdf, storage_path=storage_path
        )

        self.assertEqual([t for tokens in over_limit.values() for t in tokens], [])
        self.assertEqual(
            len([t for tokens in within_limit.values() for t in tokens]), 1
        )

    def test_a_second_extraction_keeps_the_first_images_readable(self) -> None:
        """Re-parsing a document saves under a new name instead of replacing
        the file an earlier PAWLs token still points at."""
        store = StorageImageStore()
        path = "documents/doc-chipper-reparse-test/images/page_0_img_0.jpg"

        first = store.save(path, b"first parse")
        second = store.save(path, b"second parse")
        assert first is not None and second is not None
        self.addCleanup(default_storage.delete, first)
        self.addCleanup(default_storage.delete, second)

        self.assertEqual(first, path)
        self.assertNotEqual(second, first)
        self.assertEqual(store.load(first), b"first parse")
        self.assertEqual(store.load(second), b"second parse")

    @staticmethod
    def _delete_stored_images(storage_path: str) -> None:
        if default_storage.exists(storage_path):
            for name in default_storage.listdir(storage_path)[1]:
                default_storage.delete(f"{storage_path}/{name}")


def _llamaparse_responses(request: httpx.Request) -> httpx.Response:
    """LlamaParse's answers for a one-page document: the job, then its result."""
    job = {"id": "job-1", "project_id": "project-1", "status": "COMPLETED"}
    if request.method == "POST":
        return httpx.Response(200, json=job)
    items = [
        {
            "type": "heading",
            "level": 1,
            "value": "Agreement",
            "md": "# Agreement",
            "bbox": [{"x": 61.2, "y": 39.6, "w": 489.6, "h": 39.6}],
        },
        {
            "type": "text",
            "value": "The parties agree.",
            "md": "The parties agree.",
            "bbox": [{"x": 61.2, "y": 118.8, "w": 489.6, "h": 79.2}],
        },
    ]
    page = {"page_number": 1, "page_width": 612, "page_height": 792, "success": True}
    text = {"page_number": 1, "text": "Agreement. The parties agree."}
    return httpx.Response(
        200,
        json={
            "job": job,
            "items": {"pages": [{**page, "items": items}]},
            "text": {"pages": [text]},
        },
    )


class LlamaParseAdapterTests(_IngestTestCase):
    def _configure(self) -> None:
        settings_obj = PipelineSettings.get_instance(use_cache=False)
        settings_obj.preferred_parsers = {PDF_MIME: LLAMAPARSE_PATH}
        settings_obj.set_secrets({LLAMAPARSE_PATH: {"api_key": "llx-test-key"}})
        settings_obj.save()
        PipelineSettings.clear_cache()

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    def test_pdf_ingest_persists_layout_and_stores_images(self) -> None:
        document = self._source_document(PDF_MIME, create_pdf_with_image(), "msa.pdf")
        self._configure()

        service = Mock(side_effect=_llamaparse_responses)
        client = httpx.Client(transport=httpx.MockTransport(service))
        with patch("llama_cloud.LlamaCloud", partial(LlamaCloud, http_client=client)):
            result = ingest_doc.si(user_id=self.user.id, doc_id=document.id).apply()

        self.assertEqual(result.get()["status"], "success")
        upload = service.call_args_list[0].args[0]
        self.assertEqual(upload.headers["authorization"], "Bearer llx-test-key")
        self.assertIn(b'"tier": "cost_effective"', upload.content)

        document.refresh_from_db()
        assert document.structural_annotation_set is not None
        self.assertEqual(
            sorted(
                annotation.raw_text
                for annotation in (
                    document.structural_annotation_set.structural_annotations.all()
                )
            ),
            ["Agreement", "The parties agree."],
        )
        image_tokens = [
            token
            for page in load_pawls_data(document) or []
            for token in page["tokens"]
            if token.get("is_image")
        ]
        self.assertTrue(image_tokens)
        for token in image_tokens:
            self.addCleanup(default_storage.delete, token["image_path"])
            self.assertNotIn("base64_data", token)
            self.assertTrue(
                token["image_path"].startswith(f"documents/{document.id}/images/")
            )
            self.assertTrue(default_storage.exists(token["image_path"]))

    def test_a_missing_document_or_file_parses_to_nothing(self) -> None:
        self._configure()
        parser = LlamaParseParser()

        self.assertIsNone(parser._parse_document_impl(self.user.id, 987654321))
        self.assertIsNone(
            parser._parse_document_impl(self.user.id, self._create(PDF_MIME).id)
        )

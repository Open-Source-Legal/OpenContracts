"""In-tree parsers that run on Doc Chipper keep OpenContracts' contract.

An adapter (``pipeline/base/doc_chipper.py``) reads the document from storage,
hands Doc Chipper the resolved settings and translates its errors. These tests
pin that seam: what Doc Chipper is given, what comes back, and how a failure
reaches ``ingest_doc``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, cast
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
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

from opencontractserver.documents.models import (
    Document,
    DocumentProcessingStatus,
    PipelineSettings,
)
from opencontractserver.pipeline.base.doc_chipper import (
    DocChipperParser,
    doc_chipper_errors,
    document_input,
)
from opencontractserver.pipeline.base.exceptions import DocumentParsingError
from opencontractserver.pipeline.base.file_types import FileTypeEnum
from opencontractserver.pipeline.base.settings_schema import (
    PipelineSetting,
    SettingType,
)
from opencontractserver.pipeline.parsers.oc_markdown_parser import MarkdownParser
from opencontractserver.pipeline.parsers.oc_text_parser import TxtParser
from opencontractserver.tasks.doc_tasks import ingest_doc
from opencontractserver.types.dicts import OpenContractDocExport
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

User = get_user_model()

TXT_PARSER_PATH = "opencontractserver.pipeline.parsers.oc_text_parser.TxtParser"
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
        document = Document.objects.create(
            creator=self.user,
            title="MSA",
            description="Master agreement",
            txt_extract_file=ContentFile(text.encode(), name=name),
            file_type=file_type,
            backend_lock=True,
        )
        set_permissions_for_obj_to_user(self.user, document, [PermissionTypes.CRUD])
        return document


class TxtParserIngestTests(_IngestTestCase):
    """``ingest_doc`` → adapter → Doc Chipper → ``save_parsed_data``."""

    def setUp(self) -> None:
        super().setUp()
        self.document = self._document("text/plain", TEXT, "msa.txt")

    def _store_chunkers(self, chunkers: list[dict[str, Any]]) -> None:
        settings_obj = PipelineSettings.get_instance(use_cache=False)
        settings_obj.component_settings = {TXT_PARSER_PATH: {"chunkers": chunkers}}
        settings_obj.save()
        PipelineSettings.clear_cache()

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

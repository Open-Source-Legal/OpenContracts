"""The Docling parser, end to end: OpenContracts fans the chunks out and Doc
Chipper parses and reassembles them.

The Docling service is stubbed at ``requests.post``: it answers each upload
with one token and one annotation per page of the PDF it was sent. Everything
between the storage read and the persisted annotations is real, including the
chunk Celery tasks (run eagerly) and scratch storage.
"""

from __future__ import annotations

import base64
import io
from typing import Any
from unittest.mock import Mock, patch

import requests
from celery.exceptions import Retry
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.test import TestCase
from django.test.utils import override_settings
from pypdf import PdfReader, PdfWriter

from opencontractserver.documents.models import (
    Document,
    DocumentProcessingStatus,
    PipelineSettings,
)
from opencontractserver.pipeline.base.exceptions import DocumentParsingError
from opencontractserver.pipeline.chunk_artifacts import (
    chunk_input_key,
    read_chunk_pdf,
    read_chunk_result,
)
from opencontractserver.pipeline.parsers.docling_parser_rest import DoclingParser
from opencontractserver.tasks.chunk_tasks import (
    parse_document_chunk,
    reassemble_and_save_chunks,
)
from opencontractserver.tasks.doc_tasks import ingest_doc
from opencontractserver.tests.fixtures.pdf_generator import (
    create_multi_page_pdf_with_images,
)
from opencontractserver.tests.helpers import make_test_pdf
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.pawls_images import load_pawls_data
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

User = get_user_model()

DOCLING_PATH = "opencontractserver.pipeline.parsers.docling_parser_rest.DoclingParser"
PDF_MIME = "application/pdf"
SERVICE_URL = "http://docling.test/parse/"
# Seven pages in three-page chunks, no overlap: [0, 3) [3, 6) [6, 7).
CHUNKED = {
    "service_url": SERVICE_URL,
    "extract_images": False,
    "max_pages_per_chunk": 3,
    "min_pages_for_chunking": 4,
    "chunk_overlap": 0,
}


def _page_count(pdf_bytes: bytes) -> int:
    return len(PdfReader(io.BytesIO(pdf_bytes)).pages)


def _docling_answer(url: str, **request: Any) -> Mock:
    """The service's reply to one upload: a token and an annotation per page."""
    pages = _page_count(base64.b64decode(request["json"]["pdf_base64"]))
    words = [f"Clause{i}" for i in range(pages)]
    response = Mock(status_code=200, text="ok")
    response.raise_for_status.return_value = None
    response.json.return_value = {
        "title": "Agreement",
        "content": " ".join(words),
        "description": "",
        "pawlsFileContent": [
            {
                "page": {"width": 612, "height": 792, "index": i},
                "tokens": [{"x": 72, "y": 72, "width": 60, "height": 12, "text": word}],
            }
            for i, word in enumerate(words)
        ],
        "pageCount": pages,
        "docLabels": [],
        "labelledText": [
            {
                "id": f"text-{i}",
                "annotationLabel": "Paragraph",
                "rawText": word,
                "page": i,
                "annotation_json": {
                    str(i): {
                        "bounds": {"left": 72, "top": 72, "right": 132, "bottom": 84},
                        "tokensJsons": [{"pageIndex": i, "tokenIndex": 0}],
                        "rawText": word,
                    }
                },
                "parent_id": None,
                "annotation_type": "TOKEN_LABEL",
                "structural": True,
            }
            for i, word in enumerate(words)
        ],
        "relationships": [],
    }
    return response


def _docling() -> Any:
    return patch("requests.post", side_effect=_docling_answer)


def _http_error(status_code: int, body: str) -> requests.exceptions.RequestException:
    error = requests.exceptions.RequestException(f"HTTP {status_code}")
    error.response = Mock(status_code=status_code, text=body)
    return error


class _DoclingTestCase(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="docling", password="12345678")
        self.addCleanup(PipelineSettings.clear_cache)

    def _document(self, pdf: bytes) -> Document:
        document = Document.objects.create(
            creator=self.user,
            title="MSA",
            file_type=PDF_MIME,
            backend_lock=True,
            pdf_file=ContentFile(pdf, name="msa.pdf"),
        )
        set_permissions_for_obj_to_user(self.user, document, [PermissionTypes.CRUD])
        return document

    def _store(
        self,
        component_settings: dict[str, Any],
        parser_kwargs: dict[str, Any] | None = None,
    ) -> None:
        settings_obj = PipelineSettings.get_instance(use_cache=False)
        settings_obj.component_settings = {DOCLING_PATH: component_settings}
        settings_obj.parser_kwargs = {DOCLING_PATH: parser_kwargs or {}}
        settings_obj.save()
        PipelineSettings.clear_cache()

    def _run_chunk_tasks(self, document: Document) -> tuple[list[str], list[int]]:
        """Run the chord's header by hand: one eager chunk task per descriptor."""
        descriptors = DoclingParser().prepare_chunk_inputs(document.id)
        out_keys = [
            parse_document_chunk.apply(
                kwargs=dict(
                    user_id=self.user.id,
                    doc_id=document.id,
                    parser_name=DOCLING_PATH,
                    chunk_index=descriptor["chunk_index"],
                    total_chunks=descriptor["total_chunks"],
                    page_offset=descriptor["page_offset"],
                    input_key=descriptor["input_key"],
                )
            ).get()
            for descriptor in descriptors
        ]
        return out_keys, [descriptor["page_offset"] for descriptor in descriptors]

    def _annotation_pages(self, document: Document) -> list[tuple[int, str]]:
        document.refresh_from_db()
        assert document.structural_annotation_set is not None
        annotations = document.structural_annotation_set.structural_annotations.all()
        return sorted((a.page, a.raw_text or "") for a in annotations)


@override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)
class DoclingInProcessTests(_DoclingTestCase):
    """Eager mode skips the chord, so ``ingest_doc`` parses in this process."""

    def test_zero_page_pdf_fails_permanently_without_a_request(self) -> None:
        output = io.BytesIO()
        PdfWriter().write(output)
        pdf = output.getvalue()
        document = self._document(pdf)
        self._store(CHUNKED)
        parser = DoclingParser()

        with patch("requests.post") as post:
            for parse in (
                lambda: parser.parse_pdf_bytes(pdf, doc_id=document.id),
                lambda: parser.parse_document(self.user.id, document.id),
            ):
                with self.assertRaises(DocumentParsingError) as raised:
                    parse()
                self.assertFalse(raised.exception.is_transient)
                self.assertIn("has no pages", str(raised.exception))

            with self.assertRaises(DocumentParsingError) as unplanned:
                parser.prepare_chunk_inputs(document.id)
            self.assertFalse(unplanned.exception.is_transient)
            for eager in (True, False):
                with self.subTest(eager=eager):
                    with patch(
                        "opencontractserver.tasks.doc_tasks.current_app"
                    ) as app, patch.object(ingest_doc, "retry") as retry:
                        app.conf.task_always_eager = eager
                        result = ingest_doc.si(
                            user_id=self.user.id, doc_id=document.id
                        ).apply()
                    self.assertEqual(result.get()["status"], "failed")
                    self.assertIn("has no pages", result.get()["error"])
                    retry.assert_not_called()
                    document.refresh_from_db()
                    self.assertEqual(
                        document.processing_status, DocumentProcessingStatus.FAILED
                    )
            post.assert_not_called()

    def test_small_pdf_is_one_request_named_after_the_document(self) -> None:
        document = self._document(make_test_pdf(2))
        self._store({**CHUNKED, "force_ocr": True})

        with _docling() as post:
            result = ingest_doc.si(user_id=self.user.id, doc_id=document.id).apply()

        self.assertEqual(result.get()["status"], "success")
        self.assertEqual(post.call_count, 1)
        self.assertEqual(post.call_args.args, (SERVICE_URL,))
        sent = post.call_args.kwargs["json"]
        self.assertEqual(sent["filename"], f"doc_{document.id}_chunk0.pdf")
        self.assertTrue(sent["force_ocr"])
        self.assertEqual(
            self._annotation_pages(document), [(0, "Clause0"), (1, "Clause1")]
        )

    def test_large_pdf_is_chunked_and_reassembled_onto_global_pages(self) -> None:
        document = self._document(make_test_pdf(7))
        self._store(CHUNKED)

        with _docling() as post:
            ingest_doc.si(user_id=self.user.id, doc_id=document.id).apply()

        uploaded_pages = sorted(
            _page_count(base64.b64decode(call.kwargs["json"]["pdf_base64"]))
            for call in post.call_args_list
        )
        self.assertEqual(uploaded_pages, [1, 3, 3])
        document.refresh_from_db()
        self.assertEqual(document.page_count, 7)
        # Each chunk numbers its clauses from zero; reassembly puts each on
        # the page of the whole document it came from.
        self.assertEqual(
            self._annotation_pages(document),
            [
                (0, "Clause0"),
                (1, "Clause1"),
                (2, "Clause2"),
                (3, "Clause0"),
                (4, "Clause1"),
                (5, "Clause2"),
                (6, "Clause0"),
            ],
        )

    def test_service_failures_keep_their_retry_classification(self) -> None:
        document = self._document(make_test_pdf(2))
        # No per-chunk retry: one failed request is one failed parse.
        parser = DoclingParser(component_settings=CHUNKED)
        failures = [
            (requests.exceptions.Timeout("slow"), True),
            (_http_error(429, "busy"), True),
            (_http_error(503, "overloaded"), True),
            (_http_error(500, "ConversionStatus.FAILURE: bad page"), False),
            (_http_error(400, "not a pdf"), False),
        ]
        for failure, is_transient in failures:
            with self.subTest(failure=str(failure)):
                with patch("requests.post", side_effect=failure), patch(
                    "doc_chipper.core.chunked_parser.time.sleep"
                ):
                    with self.assertRaises(DocumentParsingError) as raised:
                        parser.parse_document(self.user.id, document.id)
                self.assertIs(raised.exception.is_transient, is_transient)

    def test_a_permanent_failure_fails_the_document_without_a_retry(self) -> None:
        document = self._document(make_test_pdf(2))
        self._store(CHUNKED)

        with patch("requests.post", side_effect=_http_error(400, "not a pdf")) as post:
            ingest_doc.si(user_id=self.user.id, doc_id=document.id).apply()

        self.assertEqual(post.call_count, 1)
        document.refresh_from_db()
        self.assertEqual(document.processing_status, DocumentProcessingStatus.FAILED)

    def test_a_document_without_a_pdf_fails_before_any_request(self) -> None:
        document = Document.objects.create(
            creator=self.user, title="No file", file_type=PDF_MIME, backend_lock=True
        )
        self._store(CHUNKED)

        with self.assertRaises(DocumentParsingError) as raised:
            DoclingParser().parse_document(self.user.id, document.id)
        self.assertIs(raised.exception.is_transient, False)

        with patch("requests.post") as post:
            ingest_doc.si(user_id=self.user.id, doc_id=document.id).apply()

        post.assert_not_called()
        document.refresh_from_db()
        self.assertEqual(document.processing_status, DocumentProcessingStatus.FAILED)


@override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)
class DoclingChunkTaskTests(_DoclingTestCase):
    """The chord path, with its tasks run by hand in order."""

    def test_prepare_writes_one_scratch_pdf_per_planned_chunk(self) -> None:
        document = self._document(make_test_pdf(7))
        self._store({**CHUNKED, "chunk_overlap": 1})
        self.addCleanup(self._cleanup, document.id)

        descriptors = DoclingParser().prepare_chunk_inputs(document.id)

        # Three-page cores extended one page past each interior boundary.
        self.assertEqual(
            [
                (d["chunk_index"], d["page_offset"], d["total_chunks"])
                for d in descriptors
            ],
            [(0, 0, 3), (1, 2, 3), (2, 5, 3)],
        )
        self.assertEqual(
            [d["input_key"] for d in descriptors],
            [chunk_input_key(document.id, index) for index in range(3)],
        )
        self.assertEqual(
            [_page_count(read_chunk_pdf(d["input_key"])) for d in descriptors],
            [4, 5, 2],
        )

    def test_prepare_returns_nothing_below_the_threshold(self) -> None:
        document = self._document(make_test_pdf(3))
        self._store(CHUNKED)

        self.assertEqual(DoclingParser().prepare_chunk_inputs(document.id), [])
        self.assertFalse(default_storage.exists(chunk_input_key(document.id, 0)))

    def test_prepare_reports_an_unreadable_pdf_as_a_permanent_failure(self) -> None:
        document = self._document(b"not a pdf")
        self._store(CHUNKED)

        with self.assertRaises(DocumentParsingError) as raised:
            DoclingParser().prepare_chunk_inputs(document.id)
        self.assertIs(raised.exception.is_transient, False)

    def test_a_document_that_cannot_be_planned_fails_on_a_worker_without_a_retry(
        self,
    ) -> None:
        """On a worker ``ingest_doc`` plans the chunks before it parses."""
        self._store(CHUNKED)
        unreadable = self._document(b"not a pdf")
        without_a_file = Document.objects.create(
            creator=self.user, title="No file", file_type=PDF_MIME, backend_lock=True
        )

        for document in (unreadable, without_a_file):
            with self.subTest(document=document.title):
                with patch(
                    "opencontractserver.tasks.doc_tasks.current_app"
                ) as app, patch.object(ingest_doc, "retry") as retry, patch(
                    "requests.post"
                ) as post:
                    app.conf.task_always_eager = False
                    result = ingest_doc.si(
                        user_id=self.user.id, doc_id=document.id
                    ).apply()

                self.assertEqual(result.get()["status"], "failed")
                retry.assert_not_called()
                post.assert_not_called()
                document.refresh_from_db()
                self.assertEqual(
                    document.processing_status, DocumentProcessingStatus.FAILED
                )

    def test_chunk_task_sends_its_own_chunk_once_and_stores_the_result(self) -> None:
        document = self._document(make_test_pdf(7))
        self._store(CHUNKED)
        self.addCleanup(self._cleanup, document.id)
        descriptor = DoclingParser().prepare_chunk_inputs(document.id)[1]

        with _docling() as post:
            out_key = parse_document_chunk.apply(
                kwargs=dict(
                    user_id=self.user.id,
                    doc_id=document.id,
                    parser_name=DOCLING_PATH,
                    chunk_index=1,
                    total_chunks=3,
                    page_offset=descriptor["page_offset"],
                    input_key=descriptor["input_key"],
                )
            ).get()

        self.assertEqual(post.call_count, 1)
        sent = post.call_args.kwargs["json"]
        self.assertEqual(sent["filename"], f"doc_{document.id}_chunk1.pdf")
        self.assertEqual(
            base64.b64decode(sent["pdf_base64"]),
            read_chunk_pdf(descriptor["input_key"]),
        )
        # The stored result is still chunk-local: reassembly offsets it.
        stored = read_chunk_result(out_key)
        self.assertEqual(stored["page_count"], 3)
        self.assertEqual([a["page"] for a in stored["labelled_text"]], [0, 1, 2])

    def test_chord_run_equals_the_in_process_parse(self) -> None:
        pdf = make_test_pdf(7)
        document = self._document(pdf)
        self._store({**CHUNKED, "chunk_overlap": 1})

        with _docling():
            in_process = DoclingParser().parse_pdf_bytes(pdf, doc_id=document.id)
            out_keys, page_offsets = self._run_chunk_tasks(document)
            fanned_out = DoclingParser().reassemble_and_finalize(
                out_keys, page_offsets, document.id, self.user.id, save=False
            )

        self.assertEqual(len(out_keys), 3)
        self.assertEqual(fanned_out["page_count"], 7)
        self.assertEqual(fanned_out, in_process)

    def test_callback_persists_the_document_and_clears_scratch_storage(self) -> None:
        document = self._document(make_test_pdf(7))
        self._store(CHUNKED)

        with _docling():
            out_keys, page_offsets = self._run_chunk_tasks(document)
            reassemble_and_save_chunks.apply(
                args=(out_keys,),
                kwargs=dict(
                    doc_id=document.id,
                    user_id=self.user.id,
                    parser_name=DOCLING_PATH,
                    corpus_id=None,
                    page_offsets=page_offsets,
                ),
            ).get()

        document.refresh_from_db()
        self.assertEqual(document.page_count, 7)
        self.assertEqual(len(self._annotation_pages(document)), 7)
        for index, out_key in enumerate(out_keys):
            self.assertFalse(default_storage.exists(out_key))
            self.assertFalse(
                default_storage.exists(chunk_input_key(document.id, index))
            )

    def test_callback_stores_images_from_the_whole_pdf(self) -> None:
        """Images are extracted once, after reassembly, so their pages are the
        document's pages and their files land in Django storage."""
        pdf = create_multi_page_pdf_with_images(
            [
                {"text": f"Page {i}", "images": [{"color": "red"}] if i == 4 else []}
                for i in range(5)
            ]
        )
        document = self._document(pdf)
        self._store({**CHUNKED, "extract_images": True})

        with _docling():
            out_keys, page_offsets = self._run_chunk_tasks(document)
            DoclingParser().reassemble_and_finalize(
                out_keys, page_offsets, document.id, self.user.id
            )

        document.refresh_from_db()
        image_tokens = [
            (page["page"]["index"], token)
            for page in load_pawls_data(document) or []
            for token in page["tokens"]
            if token.get("is_image")
        ]
        self.assertEqual([page_index for page_index, _ in image_tokens], [4])
        _, token = image_tokens[0]
        self.addCleanup(default_storage.delete, token["image_path"])
        self.assertNotIn("base64_data", token)
        self.assertTrue(
            token["image_path"].startswith(f"documents/{document.id}/images/")
        )
        self.assertTrue(default_storage.exists(token["image_path"]))

    def test_stored_settings_win_over_legacy_parser_kwargs_in_a_chunk(self) -> None:
        """Issue #2115 for the chord path: the chunk task passes the legacy
        ``parser_kwargs``, which must not override an edited setting."""
        document = self._document(make_test_pdf(7))
        self._store({**CHUNKED, "force_ocr": True}, parser_kwargs={"force_ocr": False})
        self.addCleanup(self._cleanup, document.id)

        with _docling() as post:
            self._run_chunk_tasks(document)

        self.assertEqual(
            [call.kwargs["json"]["force_ocr"] for call in post.call_args_list],
            [True, True, True],
        )

    def test_chunk_task_retries_a_busy_service_and_not_a_rejected_chunk(self) -> None:
        document = self._document(make_test_pdf(7))
        self._store(CHUNKED)
        self.addCleanup(self._cleanup, document.id)
        descriptor = DoclingParser().prepare_chunk_inputs(document.id)[0]
        task_kwargs = dict(
            user_id=self.user.id,
            doc_id=document.id,
            parser_name=DOCLING_PATH,
            chunk_index=0,
            total_chunks=3,
            page_offset=0,
            input_key=descriptor["input_key"],
        )

        with patch("requests.post", side_effect=_http_error(503, "overloaded")):
            with patch.object(
                parse_document_chunk, "retry", side_effect=Retry()
            ) as retry:
                with self.assertRaises(Retry):
                    parse_document_chunk.apply(kwargs=task_kwargs).get()
        self.assertTrue(retry.call_args.kwargs["exc"].is_transient)

        with patch("requests.post", side_effect=_http_error(400, "not a pdf")) as post:
            with patch.object(parse_document_chunk, "retry") as retry:
                with self.assertRaises(DocumentParsingError) as raised:
                    parse_document_chunk.apply(kwargs=task_kwargs).get()
        self.assertFalse(raised.exception.is_transient)
        self.assertEqual(post.call_count, 1)
        retry.assert_not_called()

    @staticmethod
    def _cleanup(doc_id: int) -> None:
        from opencontractserver.pipeline.chunk_artifacts import cleanup_chunk_artifacts

        cleanup_chunk_artifacts(doc_id)

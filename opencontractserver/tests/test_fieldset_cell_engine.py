import json
from typing import Any
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.core.files.base import ContentFile
from django.test import TestCase
from pydantic_ai.messages import ModelResponse, ToolCallPart, ToolReturnPart

from opencontractserver.annotations.models import (
    SPAN_LABEL,
    Annotation,
    AnnotationLabel,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.tasks.data_extract_tasks import doc_extract_query_task
from opencontractserver.tests.cell_model import cell_answer, cell_model


class FieldsetCellEngineTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="reader")
        self.corpus = Corpus.objects.create(title="Contract corpus", creator=self.user)
        text = "The purchaser is Acme Holdings."
        original = Document.objects.create(
            title="Agreement",
            creator=self.user,
            file_type="text/plain",
            txt_extract_file=ContentFile(text.encode(), name="agreement.txt"),
        )
        self.document, _, _ = self.corpus.add_document(
            document=original, user=self.user
        )
        fieldset = Fieldset.objects.create(name="Parties", creator=self.user)
        self.column = Column.objects.create(
            name="Purchasers",
            query="Identify purchasers",
            output_type="name: str",
            extract_is_list=True,
            fieldset=fieldset,
            creator=self.user,
        )
        self.extract = Extract.objects.create(
            corpus=self.corpus, fieldset=fieldset, creator=self.user
        )
        self.cell = Datacell.objects.create(
            extract=self.extract,
            column=self.column,
            document=self.document,
            creator=self.user,
        )
        label = AnnotationLabel.objects.create(
            text="Party", creator=self.user, label_type=SPAN_LABEL
        )
        self.passage = Annotation.objects.create(
            document=self.document,
            corpus=self.corpus,
            raw_text=text,
            annotation_label=label,
            annotation_type=SPAN_LABEL,
            creator=self.user,
            json={"start": 0, "end": len(text)},
        )

    def run_cell(self):
        doc_extract_query_task.si(self.cell.pk, similarity_top_k=3).apply().get()
        self.cell.refresh_from_db()

    def test_retrieval_typed_list_grounding_and_redelivery(self):
        def respond(messages, info):
            returns = [
                p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)
            ]
            if not returns:
                return ModelResponse(
                    parts=[ToolCallPart("search_annotations", {"query": "purchaser"})]
                )
            hits = returns[-1].content
            assert isinstance(hits, list)
            hit = hits[0]
            self.assertEqual(hit["annotation_id"], str(self.passage.pk))
            name = hit["text"].split(" is ")[1].rstrip(".")
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        info.output_tools[0].name, {"response": [{"name": name}]}
                    )
                ]
            )

        with cell_model(respond):
            self.run_cell()
            self.assertEqual(self.cell.data, {"data": [{"name": "Acme Holdings"}]})
            self.assertIsNotNone(self.cell.completed)
            self.assertIsNone(self.cell.failed)
            sources = self.cell.sources
            self.assertTrue(sources.filter(pk=self.passage.pk).exists())
            grounded = sources.get(is_grounding_source=True)
            self.assertEqual(grounded.json, {"start": 17, "end": 30})
            self.assertEqual(grounded.raw_text, "Acme Holdings")
            self.assertEqual(grounded.corpus_id, self.corpus.pk)
            self.assertIn("search_annotations", self.cell.llm_call_log or "")
            self.run_cell()
            self.assertEqual(
                set(sources.values_list("pk", flat=True)),
                {self.passage.pk, grounded.pk},
            )

    def test_pdf_without_text_extract_grounds_to_second_page_tokens(self):
        from opencontractserver.annotations.models import TOKEN_LABEL
        from opencontractserver.tests.test_extraction_grounding import (
            _build_pawls_for_text,
        )

        self.document.file_type = "application/pdf"
        self.document.txt_extract_file = ""
        pawls = _build_pawls_for_text(["Agreement", "The seller is Northwind Traders."])
        self.document.pawls_parse_file.save(
            "agreement.pawls", ContentFile(pawls.encode())
        )
        with cell_answer(lambda prompt: [{"name": "Northwind Traders"}]):
            self.run_cell()
        self.assertIsNone(self.cell.failed, self.cell.stacktrace)
        source = self.cell.sources.get(is_grounding_source=True)
        self.assertEqual(source.annotation_type, TOKEN_LABEL)
        self.assertEqual(source.page, 1)
        self.assertIn("Northwind Traders", source.raw_text or "")

    def test_null_with_only_annotation_excerpts_is_not_verified_absence(self):
        self.document.txt_extract_file = ""
        self.document.save(update_fields=["txt_extract_file"])
        with cell_answer(lambda prompt: None):
            self.run_cell()
        self.assertIsNotNone(self.cell.failed)
        self.assertIn(
            "failure_mode=insufficient_document_text", self.cell.stacktrace or ""
        )
        self.assertFalse(self.cell.sources.exists())

    def test_semantic_search_uses_cell_scope_and_rejects_hits_outside_index(self):
        from opencontractserver.llms.vector_stores.core_vector_stores import (
            VectorSearchResult,
        )

        foreign = Annotation.objects.create(
            document=self.document.source_document,
            raw_text="Private supplier",
            creator=self.user,
            annotation_label=self.passage.annotation_label,
            annotation_type=SPAN_LABEL,
        )

        def respond(messages, info):
            returns = [
                p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)
            ]
            if not returns:
                return ModelResponse(
                    parts=[ToolCallPart("similarity_search", {"query": "buyer"})]
                )
            hits = returns[-1].content
            assert isinstance(hits, list)
            self.assertEqual(
                [r["annotation_id"] for r in hits],
                [str(self.passage.pk)],
            )
            return ModelResponse(
                parts=[ToolCallPart(info.output_tools[0].name, {"response": []})]
            )

        with patch(
            "opencontractserver.extracts.services.cell_document.CoreAnnotationVectorStore"
        ) as store, cell_model(respond):
            search = store.return_value.hybrid_search
            search.return_value = [
                VectorSearchResult(foreign),
                VectorSearchResult(self.passage),
            ]
            self.run_cell()
        self.assertIsNone(self.cell.failed)
        self.assertEqual(self.cell.data, {"data": []})
        self.assertEqual(store.call_args.kwargs["user_id"], self.user.pk)
        self.assertEqual(store.call_args.kwargs["corpus_id"], self.corpus.pk)
        self.assertEqual(store.call_args.kwargs["document_id"], self.document.pk)
        self.assertEqual(search.call_args.args[0].similarity_top_k, 3)
        self.assertEqual(list(self.cell.sources.all()), [self.passage])

    def test_invalid_output_retries_and_persists_model_history(self):
        prompts = []

        def invalid(prompt):
            prompts.append(prompt)
            return "wrong type"

        with cell_answer(invalid):
            self.run_cell()
        from oc_extract.constants import STRUCTURED_OUTPUT_RETRIES

        self.assertEqual(len(prompts), 1 + STRUCTURED_OUTPUT_RETRIES)
        self.assertIn("failure_mode=invalid_output", self.cell.stacktrace or "")
        history = json.loads(self.cell.llm_call_log or "")
        self.assertTrue(
            any(
                part.get("outcome") == "retried"
                for message in history
                for part in message["parts"]
            )
        )
        self.assertIsNone(self.cell.completed)

    def test_provider_failure_settles_cell_and_keeps_diagnostics(self):
        def unavailable(messages, info):
            raise OSError("provider unavailable")

        with cell_model(unavailable):
            self.run_cell()
        self.assertIsNotNone(self.cell.failed)
        self.assertIn("failure_mode=exception", self.cell.stacktrace or "")
        self.assertIn("OSError: provider unavailable", self.cell.stacktrace or "")
        self.assertTrue(json.loads(self.cell.llm_call_log or ""))
        self.assertIsNone(self.cell.completed)

    def test_absent_value_and_successful_retry(self):
        with cell_answer(lambda prompt: None):
            self.run_cell()
        self.assertIsNone(self.cell.completed)
        self.assertIsNotNone(self.cell.failed)
        self.assertIn("failure_mode=agent_committed_none", self.cell.stacktrace or "")
        self.assertTrue(json.loads(self.cell.llm_call_log or ""))
        self.assertFalse(self.cell.sources.exists())
        with cell_answer(lambda prompt: []):
            self.run_cell()
        self.assertEqual(self.cell.data, {"data": []})
        self.assertIsNone(self.cell.stacktrace)
        self.assertIsNone(self.cell.failed)

    def assert_permission_failure(self):
        """The cell settles as denied; the task returns, so a chord can finish."""
        self.cell.refresh_from_db()
        self.assertIsNotNone(self.cell.failed)
        self.assertIsNone(self.cell.completed)
        self.assertTrue(
            (self.cell.stacktrace or "").startswith("failure_mode=permission_denied"),
            self.cell.stacktrace,
        )
        self.assertEqual(self.cell.data, {})
        self.assertFalse(self.cell.sources.exists())

    def assert_denied_before_read(self):
        with patch(
            "opencontractserver.extracts.services.cell_document.read_document_plain_text"
        ) as read, cell_model(lambda *_: None) as provider:
            self.run_cell()  # Must not raise: that would strand the chord.
        read.assert_not_called()
        provider.assert_not_awaited()
        self.assert_permission_failure()
        self.assertIsNone(self.cell.llm_call_log)

    def test_scope_change_during_extraction_settles_without_saving(self):
        with patch(
            "opencontractserver.tasks.data_extract_tasks.authorized_corpus",
            side_effect=PermissionDenied("Document is unavailable for extraction."),
        ), cell_answer(lambda prompt: [{"name": "Acme Holdings"}]):
            self.run_cell()
        self.assert_permission_failure()
        self.assertFalse(Annotation.objects.filter(is_grounding_source=True).exists())

    def test_semantic_search_denial_is_a_permission_failure(self):
        def respond(messages, info):
            returns = [
                p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)
            ]
            if not returns:
                return ModelResponse(
                    parts=[ToolCallPart("similarity_search", {"query": "buyer"})]
                )
            return ModelResponse(
                parts=[ToolCallPart(info.output_tools[0].name, {"response": []})]
            )

        with patch(
            "opencontractserver.extracts.services.cell_document.CoreAnnotationVectorStore"
        ) as store, cell_model(respond):
            store.return_value.hybrid_search.side_effect = PermissionDenied(
                "Corpus access was revoked."
            )
            self.run_cell()
        self.assert_permission_failure()
        self.assertIn("Corpus access was revoked.", self.cell.stacktrace or "")
        self.assertNotIn("failure_mode=exception", self.cell.stacktrace or "")

    def test_document_permission_denied(self):
        self.cell.creator = get_user_model().objects.create_user(username="outsider")
        self.cell.save()
        self.assert_denied_before_read()

    def test_readable_document_and_unrelated_readable_corpus(self):
        self.extract.corpus = Corpus.objects.create(
            title="Other corpus", creator=self.user
        )
        self.extract.save()
        self.assert_denied_before_read()

    def test_document_read_grant_without_corpus_read(self):
        from opencontractserver.types.enums import PermissionTypes
        from opencontractserver.utils.permissioning import (
            set_permissions_for_obj_to_user,
        )

        user = get_user_model().objects.create_user(username="document-reader")
        set_permissions_for_obj_to_user(user, self.document, [PermissionTypes.READ])
        self.cell.creator = user
        self.cell.save()
        self.assertTrue(self.document.user_can(user, PermissionTypes.READ))
        self.assert_denied_before_read()

    def second_cell(self):
        column = Column.objects.create(
            name="Buyer",
            query="Who buys?",
            output_type="str",
            fieldset=self.column.fieldset,
            creator=self.user,
        )
        return Datacell.objects.create(
            extract=self.extract,
            column=column,
            document=self.document,
            creator=self.user,
        )

    def run_task(self, cell):
        doc_extract_query_task.si(cell.pk).apply().get()
        cell.refresh_from_db()
        return cell

    def test_other_columns_grounding_is_not_offered_as_evidence(self):
        from opencontractserver.constants.annotations import OC_EXTRACT_SOURCE_LABEL

        with cell_answer(lambda prompt: [{"name": "Acme Holdings"}]):
            self.run_cell()
        grounded = self.cell.sources.get(is_grounding_source=True)
        seen: dict[str, Any] = {}

        def respond(messages, info):
            returns = [
                p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)
            ]
            if not returns:
                return ModelResponse(
                    parts=[
                        ToolCallPart("list_annotation_labels", {}),
                        ToolCallPart("search_annotations", {"query": "Acme Holdings"}),
                    ]
                )
            seen.update({p.tool_name: p.content for p in returns})
            return ModelResponse(
                parts=[ToolCallPart(info.output_tools[0].name, {"response": "Acme"})]
            )

        with cell_model(respond):
            other = self.run_task(self.second_cell())
        self.assertIsNone(other.failed, other.stacktrace)
        self.assertNotIn(OC_EXTRACT_SOURCE_LABEL, seen["list_annotation_labels"])
        hit_ids = [hit["annotation_id"] for hit in seen["search_annotations"]]
        self.assertEqual(hit_ids, [str(self.passage.pk)])
        self.assertNotIn(grounded.pk, other.sources.values_list("pk", flat=True))

    def test_retry_discards_grounding_rows_no_cell_cites(self):
        other = self.second_cell()
        with cell_answer(lambda prompt: [{"name": "Acme Holdings"}]):
            self.run_cell()
        with cell_answer(lambda prompt: "Acme Holdings"):
            self.run_task(other)
        shared = self.cell.sources.get(is_grounding_source=True)
        self.assertEqual(other.sources.get(is_grounding_source=True), shared)

        # One cell moves to another span: the row it shares survives.
        with cell_answer(lambda prompt: [{"name": "purchaser"}]):
            self.run_cell()
        self.assertTrue(Annotation.objects.filter(pk=shared.pk).exists())
        # The last citing cell moves too: nothing cites the row, so it goes.
        with cell_answer(lambda prompt: "purchaser"):
            self.run_task(other)
        self.assertFalse(Annotation.objects.filter(pk=shared.pk).exists())
        remaining = Annotation.objects.filter(is_grounding_source=True)
        self.assertEqual(remaining.count(), 1)
        self.assertEqual(remaining.get().raw_text, "purchaser")

    def test_retry_keeps_grounding_rows_referenced_outside_cells(self):
        from opencontractserver.annotations.models import Note

        with cell_answer(lambda prompt: [{"name": "Acme Holdings"}]):
            self.run_cell()
        grounded = self.cell.sources.get(is_grounding_source=True)
        note = Note.objects.create(
            title="Check the buyer",
            document=self.document,
            annotation=grounded,
            creator=self.user,
        )
        with cell_answer(lambda prompt: [{"name": "purchaser"}]):
            self.run_cell()
        self.assertFalse(self.cell.sources.filter(pk=grounded.pk).exists())
        self.assertTrue(Annotation.objects.filter(pk=grounded.pk).exists())
        note.refresh_from_db()
        self.assertEqual(note.annotation_id, grounded.pk)

    def use_corpusless_extract(self, creator):
        extract = Extract.objects.create(
            corpus=None, fieldset=self.column.fieldset, creator=creator
        )
        self.cell = Datacell.objects.create(
            extract=extract, column=self.column, document=self.document, creator=creator
        )

    def test_corpusless_extract_after_soft_delete_resolves_surviving_path(self):
        """A removed document keeps extracting through its pre-delete path row.

        Soft delete flips the live row to ``is_current=False`` (still
        ``is_deleted=False``) and adds a tombstone, so the removal does not
        strand the cell.
        """
        from opencontractserver.documents.models import DocumentPath
        from opencontractserver.extracts.services.cell_document import (
            authorized_corpus,
        )

        self.corpus.remove_document(document=self.document, user=self.user)
        self.assertFalse(
            DocumentPath.objects.filter(
                document=self.document, is_current=True, is_deleted=False
            ).exists()
        )
        self.use_corpusless_extract(self.user)
        self.assertEqual(authorized_corpus(self.cell), self.corpus)
        with cell_answer(lambda prompt: [{"name": "Acme Holdings"}]):
            self.run_cell()
        self.assertIsNone(self.cell.failed, self.cell.stacktrace)
        self.assertEqual(self.cell.data, {"data": [{"name": "Acme Holdings"}]})

    def test_corpusless_extract_over_document_in_unreadable_corpus_runs_standalone(
        self,
    ):
        from opencontractserver.types.enums import PermissionTypes
        from opencontractserver.utils.permissioning import (
            set_permissions_for_obj_to_user,
        )

        reader = get_user_model().objects.create_user(username="shared-reader")
        set_permissions_for_obj_to_user(reader, self.document, [PermissionTypes.READ])
        self.use_corpusless_extract(reader)
        with cell_answer(lambda prompt: [{"name": "Acme Holdings"}]):
            self.run_cell()
        self.assertIsNone(self.cell.failed, self.cell.stacktrace)
        self.assertEqual(self.cell.data, {"data": [{"name": "Acme Holdings"}]})
        # Standalone: nothing is written into the corpus the reader cannot see.
        self.assertFalse(Annotation.objects.filter(is_grounding_source=True).exists())
        self.assertFalse(self.cell.sources.exists())

    def test_long_document_run_compacts_older_tool_returns(self):
        from oc_extract.constants import MAX_TEXT_SLICE_CHARS
        from opencontractserver.constants.context_guardrails import (
            IN_RUN_TRIM_NOTICE_MARKER,
        )

        reads = 6
        text = "".join(f"Clause {i}. The purchaser pays on time. " for i in range(4000))
        self.document.txt_extract_file.save("long.txt", ContentFile(text.encode()))
        self.corpus.preferred_llm = "openai:gpt-4"  # An 8,192-token window.
        self.corpus.save()
        sent = []

        def respond(messages, info):
            sent.append(messages)
            returns = [
                p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)
            ]
            if len(returns) < reads:
                start = len(returns) * MAX_TEXT_SLICE_CHARS
                return ModelResponse(
                    parts=[ToolCallPart("load_document_text", {"start": start})]
                )
            return ModelResponse(
                parts=[ToolCallPart(info.output_tools[0].name, {"response": []})]
            )

        with cell_model(respond):
            self.run_cell()
        self.assertIsNone(self.cell.failed, self.cell.stacktrace)
        returns = [
            p for m in sent[-1] for p in m.parts if isinstance(p, ToolReturnPart)
        ]
        self.assertEqual(len(returns), reads)
        self.assertIn(IN_RUN_TRIM_NOTICE_MARKER, str(returns[0].content))
        self.assertNotIn(IN_RUN_TRIM_NOTICE_MARKER, str(returns[-1].content))
        # The stored log keeps the full history; only requests are compacted.
        self.assertNotIn(IN_RUN_TRIM_NOTICE_MARKER, self.cell.llm_call_log or "")

    def test_unbuildable_model_still_settles_as_an_engine_failure(self):
        # The compaction wrapper must not move model-construction errors out
        # of the engine, which settles them instead of stranding the chord.
        with patch(
            "opencontractserver.tasks.data_extract_tasks.abuild_agent_model",
            return_value="no-such-provider:model",
        ):
            self.run_cell()
        self.assertIsNotNone(self.cell.failed)
        self.assertIn("failure_mode=exception", self.cell.stacktrace or "")

    def test_invalid_column_stores_no_model_log(self):
        self.column.query = None
        self.column.match_text = None
        self.column.save()
        with cell_model(lambda *_: None), self.assertRaises(ValueError):
            self.run_cell()
        self.cell.refresh_from_db()
        self.assertIn("failure_mode=invalid_column", self.cell.stacktrace or "")
        self.assertIsNone(self.cell.llm_call_log)

    def test_browser_cassette_replays_search_and_typed_title(self):
        import os
        from pathlib import Path

        cassette = (
            Path(__file__).parent
            / "fixtures/cassettes/e2e_extract_pdf_workflow/extract.yaml"
        )
        self.column.output_type = "str"
        self.column.extract_is_list = False
        self.column.save()
        self.corpus.preferred_llm = "openai:gpt-4o"
        self.corpus.save()
        with patch.dict(
            os.environ,
            {
                "OC_LLM_VCR_MODE": "replay",
                "OC_LLM_VCR_CASSETTE": str(cassette),
                "OPENAI_API_KEY": "cassette-only",
            },
        ), patch(
            "opencontractserver.llms.vector_stores.core_vector_stores."
            "CoreAnnotationVectorStore._generate_query_embedding",
            return_value=None,
        ):
            self.run_cell()
        self.assertIsNone(self.cell.failed, self.cell.stacktrace or "")
        self.assertEqual(self.cell.data, {"data": "TITLE 1-GENERAL PROVISIONS"})
        self.assertIn("similarity_search", self.cell.llm_call_log or "")

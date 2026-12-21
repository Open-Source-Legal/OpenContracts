"""Integration coverage for agent evidence and comparable passage budgets."""

from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import TestCase

from opencontractserver.annotations.models import Annotation, StructuralAnnotationSet
from opencontractserver.benchmarks.retrieval import probe_retrieval
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.llms.vector_stores.core_vector_stores import (
    CoreAnnotationVectorStore,
    VectorSearchResult,
)
from opencontractserver.llms.vector_stores.pydantic_ai_vector_stores import (
    PydanticAIAnnotationVectorStore,
    PydanticAIVectorSearchResponse,
)


class RetrievalEvidenceTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="evidence-user")
        self.corpus = Corpus.objects.create(creator=self.user, title="Evidence")
        structural = StructuralAnnotationSet.objects.create(
            content_hash="a" * 64,
            creator=self.user,
            parser_name="Test",
            parser_version="1",
        )
        Document.objects.create(
            title="Unscoped original",
            creator=self.user,
            structural_annotation_set=structural,
        )
        self.doc = Document.objects.create(
            title="Current copy",
            creator=self.user,
            structural_annotation_set=structural,
        )
        DocumentPath.objects.create(
            document=self.doc,
            corpus=self.corpus,
            path="/contract.txt",
            version_number=3,
            is_current=True,
            creator=self.user,
        )
        self.hit = Annotation.objects.create(
            creator=self.user,
            page=2,
            structural=True,
            structural_set=structural,
            raw_text="Payment due",
            json={"start": 12, "end": 23},
        )
        self.scope = {"user_id": self.user.pk, "corpus_id": self.corpus.pk}

    def test_scoped_source_keeps_original_span_and_content(self):
        store = PydanticAIAnnotationVectorStore(**self.scope)
        for response in (
            store.search_sync(query_text="payment", mode="fts"),
            async_to_sync(store.search_annotations)(query_text="payment", mode="fts"),
        ):
            self.assertEqual(response.total_results, 1)
            row = response.results[0]
            self.assertEqual(row["rank"], 1)
            self.assertEqual(row["document_id"], self.doc.pk)
            self.assertEqual(row["document_title"], self.doc.title)
            self.assertEqual(row["document_version"], 3)
            self.assertEqual(row["corpus_id"], self.corpus.pk)
            self.assertEqual(row["content"], self.hit.raw_text)
            self.assertEqual(row["json"], self.hit.json)
            self.assertEqual(row["page"], 2)
        self.hit.refresh_from_db()
        self.assertIsNone(self.hit.document_id)

    def test_corpus_probe_resolves_scope_and_charges_every_document(self):
        other = Document.objects.create(creator=self.user)
        first = Annotation.objects.create(
            document=other,
            creator=self.user,
            json={"start": 0, "end": 5},
            raw_text="other",
        )
        hits = [VectorSearchResult(annotation=a) for a in (first, self.hit, first)]
        with patch.object(
            CoreAnnotationVectorStore, "search", return_value=hits
        ) as search:
            report = probe_retrieval(
                **self.scope,
                document_id=self.doc.pk,
                query_text="due",
                top_k=3,
                corpus_wide=True,
                search_mode="fts",
                character_budget=9,
                disable_reranking=True,
            )
        self.assertEqual(search.call_args.args[0].mode, "fts")
        self.assertEqual(report.annotation_ids, [first.pk, self.hit.pk])
        self.assertEqual(report.document_ids, [other.pk, self.doc.pk])
        self.assertEqual(report.spans, [(0, 5), (12, 16)])
        self.assertEqual(self.hit.json, {"start": 12, "end": 23})

    def test_disabled_reranking_skips_configured_provider(self):
        with patch(
            "opencontractserver.pipeline.utils.get_default_reranker_instance"
        ) as lookup:
            result = probe_retrieval(
                **self.scope,
                document_id=self.doc.pk,
                query_text="payment",
                top_k=3,
                search_mode="fts",
                disable_reranking=True,
            )
        lookup.assert_not_called()
        self.assertEqual(result.spans, [(12, 23)])
        self.assertEqual(result.document_ids, [self.doc.pk])

    def test_standalone_document_resolves_only_the_selected_copy(self):
        store = CoreAnnotationVectorStore(
            document_id=self.doc.pk, user_id=self.user.pk, embedder_path="fake"
        )
        hits = [VectorSearchResult(annotation=self.hit)]
        response = PydanticAIVectorSearchResponse.from_core_results(hits, store=store)
        row = response.results[0]
        self.assertEqual(row["document_id"], self.doc.pk)
        self.assertEqual(row["document_title"], self.doc.title)
        self.assertIsNone(row["document_version"])
        self.assertIsNone(row["corpus_id"])

    def test_stale_results_lose_unresolvable_structural_evidence(self):
        hits = [VectorSearchResult(annotation=self.hit)]
        store = CoreAnnotationVectorStore(**self.scope)

        def resolve():
            return PydanticAIVectorSearchResponse.from_core_results(
                hits, store=store
            ).results

        store.user_id = -1
        self.assertEqual(resolve(), [])
        store.user_id = self.user.pk
        self.assertEqual(len(resolve()), 1)
        DocumentPath.objects.filter(document=self.doc).update(is_deleted=True)
        self.assertEqual(resolve(), [])

    def test_a_live_copy_in_the_corpus_supports_the_hit(self):
        """Corpus READ covers every live copy, whoever owns it. A copy in the
        trash supports nothing, and the remaining live copy names the hit."""
        owner = get_user_model().objects.create_user(username="copy-owner")
        private = Document.objects.create(
            title="Private copy",
            creator=owner,
            structural_annotation_set=self.doc.structural_annotation_set,
        )
        DocumentPath.objects.create(
            document=private,
            corpus=self.corpus,
            path="/private.txt",
            version_number=1,
            is_current=True,
            creator=owner,
        )
        store = PydanticAIAnnotationVectorStore(**self.scope)
        page = store.search_sync(query_text="payment", mode="fts")
        self.assertEqual([row["document_id"] for row in page.results], [self.doc.pk])
        DocumentPath.objects.filter(document=self.doc).update(is_deleted=True)
        page = store.search_sync(query_text="payment", mode="fts")
        self.assertEqual([row["document_id"] for row in page.results], [private.pk])
        DocumentPath.objects.filter(document=private).update(is_deleted=True)
        report = probe_retrieval(
            **self.scope,
            document_id=self.doc.pk,
            corpus_wide=True,
            query_text="payment",
            top_k=3,
            search_mode="fts",
        )
        self.assertEqual(report.annotation_ids, [])

    def test_budget_skips_invalid_offsets_and_stops_at_exact_boundary(self):
        hits = [
            VectorSearchResult(
                annotation=Annotation(
                    document=self.doc, json={"start": start, "end": end}
                )
            )
            for start, end in ((True, 3), (-1, 1), (7, 7), (4, 9), (8, 16))
        ]
        with patch.object(CoreAnnotationVectorStore, "search", return_value=hits):
            result = probe_retrieval(
                **self.scope,
                document_id=self.doc.pk,
                query_text="due",
                top_k=5,
                character_budget=5,
            )
        self.assertEqual(result.spans, [(4, 9)])
        with self.assertRaisesRegex(ValueError, "character_budget"):
            probe_retrieval(
                **self.scope,
                document_id=self.doc.pk,
                query_text="due",
                top_k=5,
                character_budget=0,
            )

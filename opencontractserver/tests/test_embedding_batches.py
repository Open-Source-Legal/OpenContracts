"""Database and provider regression tests for batch ingestion."""

from unittest.mock import MagicMock, patch

import openai
from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from opencontractserver.annotations.models import (
    Annotation,
    Embedding,
    StructuralAnnotationSet,
)
from opencontractserver.documents.models import Document
from opencontractserver.pipeline.embedders.test_embedder import TestEmbedder as Provider
from opencontractserver.tasks.embeddings_task import (
    _batch_embed_text_annotations,
    calculate_embeddings_for_annotation_batch,
)


class BatchWritesTest(TestCase):
    path: str
    rows: list[Annotation]

    @classmethod
    def setUpTestData(cls):
        user = get_user_model().objects.create_user(username="batch-writes")
        parent = StructuralAnnotationSet.objects.create(
            content_hash="a" * 64, creator=user, parser_name="Test", parser_version="1"
        )
        Document.objects.create(creator=user, structural_annotation_set=parent)
        cls.rows = Annotation.objects.bulk_create(
            [
                Annotation(
                    creator=user,
                    structural=True,
                    structural_set=parent,
                    raw_text=f"passage {n}",
                    page=1,
                )
                for n in range(32)
            ]
        )
        cls.path = f"{Provider.__module__}.{Provider.__name__}"

    def run_batch(self, rows):
        with patch.object(
            Provider,
            "embed_texts_batch",
            side_effect=lambda texts, **kw: [[0.5] * 384 for _ in texts],
        ):
            return calculate_embeddings_for_annotation_batch.run(
                [row.pk for row in rows], embedder_path=self.path
            )

    def test_query_count_and_idempotency(self):
        self.rows[0].add_embedding(self.path, [0.1] * 768, configuration="old")
        for attempt in range(2):
            with CaptureQueriesContext(connection) as queries:
                result = self.run_batch(self.rows)
            self.assertEqual(result["succeeded"], 32, result["errors"])
            self.assertLessEqual(len(queries), 12)
            saved = Embedding.objects.filter(embedder_path=self.path)
            self.assertEqual(saved.count(), 32)
            self.assertFalse(saved.filter(vector_768__isnull=False).exists())
            self.assertFalse(saved.filter(vector_384__isnull=True).exists())
            self.assertEqual(
                saved.get(annotation_id=self.rows[0].pk).creator_id,
                self.rows[0].creator_id,
            )

    def test_batch_error_falls_back_to_individual_upserts(self):
        with patch.object(
            Embedding.objects, "bulk_create", side_effect=IntegrityError("conflict")
        ) as bulk:
            result = self.run_batch(self.rows[:2])
        bulk.assert_called_once()
        self.assertEqual(result["succeeded"], 2)
        self.assertEqual(Embedding.objects.filter(embedder_path=self.path).count(), 2)

    def test_malformed_vector_does_not_discard_valid_sibling(self):
        first, second = self.rows[:2]
        with patch.object(
            Provider, "embed_texts_batch", return_value=[0.5, [0.5] * 384]
        ):
            result = calculate_embeddings_for_annotation_batch.run(
                [first.pk, second.pk], embedder_path=self.path
            )
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["succeeded"], 1)
        self.assertIn(f"Annotation {first.pk}:", result["errors"][0])
        self.assertEqual(
            Embedding.objects.get(embedder_path=self.path).annotation_id, second.pk
        )

    def test_exhausted_sdk_transient_errors_reach_celery(self):
        provider = Provider()
        for exc in (
            openai.RateLimitError(
                "busy", response=MagicMock(status_code=429), body=None
            ),
            openai.APITimeoutError(request=MagicMock()),
            openai.APIStatusError(
                "down", response=MagicMock(status_code=503), body=None
            ),
        ):
            with self.subTest(exc=type(exc)), patch.object(
                provider, "embed_texts_batch", side_effect=exc
            ), self.assertRaises(type(exc)):
                _batch_embed_text_annotations(
                    self.rows[:1], provider, self.path, 10, {"failed": 0, "errors": []}
                )

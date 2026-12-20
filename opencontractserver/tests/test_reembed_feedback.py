"""Regression coverage for corpus repair identity resolution."""

from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from opencontractserver.annotations.models import Annotation, Embedding
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services.corpus_service import CorpusService
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.pipeline.embedders.test_embedder import (
    TestEmbedder as DeterministicEmbedder,
)
from opencontractserver.utils.embedding_identity import embedding_configuration


class TestRepairIdentity(TestCase):
    def setUp(self):
        self.path = "opencontractserver.pipeline.embedders.test_embedder.TestEmbedder"
        self.user = get_user_model().objects.create_user(username="repair-feedback")
        self.corpus = Corpus.objects.create(
            title="Repair", creator=self.user, preferred_embedder=self.path
        )
        document = Document.objects.create(title="Document", creator=self.user)
        DocumentPath.objects.create(
            corpus=self.corpus,
            document=document,
            path="/repair.txt",
            version_number=1,
            creator=self.user,
        )
        self.annotation = Annotation.objects.create(
            document=document, raw_text="Nonblank text", creator=self.user
        )
        Annotation.objects.create(document=document, raw_text="\f ", creator=self.user)
        self.configuration = embedding_configuration(DeterministicEmbedder())
        Embedding.objects.create(
            annotation=self.annotation,
            embedder_path=self.path,
            configuration=self.configuration,
            vector_384=[1.0] * 384,
            creator=self.user,
        )

    def test_unknown_identity_treats_stored_vector_as_missing(self):
        with patch(
            "opencontractserver.utils.embedding_identity.search_identity",
            return_value=("", None),
        ) as resolve:
            self.assertEqual(
                CorpusService.count_annotations_missing_embeddings(
                    self.corpus, self.path
                ),
                1,
            )
        resolve.assert_called_once_with(self.path)

    def test_switching_embedder_skips_missing_vector_count(self):
        from config.graphql.corpus_mutations import _mutate_ReEmbedCorpus
        from opencontractserver.utils.ids import to_global_id

        Corpus.objects.filter(pk=self.corpus.pk).update(
            preferred_embedder="old.Embedder"
        )
        info = SimpleNamespace(context=SimpleNamespace(user=self.user))
        with patch.object(
            CorpusService,
            "count_annotations_missing_embeddings",
            side_effect=AssertionError("Switching must not read vectors"),
        ) as count, patch(
            "opencontractserver.tasks.corpus_tasks.reembed_corpus.delay"
        ) as dispatch:
            with self.captureOnCommitCallbacks(execute=True):
                result = _mutate_ReEmbedCorpus(
                    SimpleNamespace,
                    None,
                    info,
                    to_global_id("CorpusType", self.corpus.pk),
                    self.path,
                )
        self.assertTrue(result.ok)
        count.assert_not_called()
        dispatch.assert_called_once_with(
            corpus_id=self.corpus.pk, new_embedder_path=self.path
        )
        self.corpus.refresh_from_db()
        self.assertTrue(self.corpus.backend_lock)

    def test_unresolvable_provider_treats_stored_vector_as_missing(self):
        unknown = "missing.module.Embedder"
        Embedding.objects.filter(annotation=self.annotation).update(
            embedder_path=unknown
        )
        self.assertEqual(
            CorpusService.count_annotations_missing_embeddings(self.corpus, unknown), 1
        )

    def test_valid_stored_vector_is_not_missing(self):
        self.assertEqual(
            CorpusService.count_annotations_missing_embeddings(self.corpus, self.path),
            0,
        )

    def test_explicit_invalid_identity_treats_stored_vector_as_missing(self):
        for configuration, dimension in (
            ("", 384),
            (self.configuration, 123),
        ):
            with self.subTest(configuration=configuration, dimension=dimension):
                self.assertEqual(
                    CorpusService.count_annotations_missing_embeddings(
                        self.corpus,
                        self.path,
                        dimension=dimension,
                        configuration=configuration,
                    ),
                    1,
                )

    def test_same_embedder_counts_and_only_dispatches_missing_vectors(self):
        from config.graphql.corpus_mutations import _mutate_ReEmbedCorpus
        from opencontractserver.utils.ids import to_global_id

        info = SimpleNamespace(context=SimpleNamespace(user=self.user))
        for configuration, expected_dispatches in ((self.configuration, 0), ("", 1)):
            with self.subTest(configuration=configuration):
                Embedding.objects.filter(annotation=self.annotation).update(
                    configuration=configuration
                )
                with patch.object(
                    CorpusService,
                    "count_annotations_missing_embeddings",
                    wraps=CorpusService.count_annotations_missing_embeddings,
                ) as count, patch(
                    "opencontractserver.tasks.corpus_tasks.reembed_corpus.delay"
                ) as dispatch:
                    with self.captureOnCommitCallbacks(execute=True):
                        result = _mutate_ReEmbedCorpus(
                            SimpleNamespace,
                            None,
                            info,
                            to_global_id("CorpusType", self.corpus.pk),
                            self.path,
                        )
                self.assertTrue(result.ok)
                count.assert_called_once()
                self.assertEqual(dispatch.call_count, expected_dispatches)
                if expected_dispatches:
                    self.assertIn("1 annotation(s)", result.message)
                else:
                    self.assertIn("No re-embedding needed", result.message)

    def test_unsupported_dimension_treats_stored_vector_as_missing(self):
        with patch(
            "opencontractserver.utils.embedding_identity.search_identity",
            return_value=(self.configuration, 123),
        ):
            self.assertEqual(
                CorpusService.count_annotations_missing_embeddings(
                    self.corpus, self.path
                ),
                1,
            )

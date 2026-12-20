"""
Tests for verifying that Embeddings associated with Documents, Annotations, and Notes
can be created and queried via the manager-provided vector search methods, using the
new mixin-based approach to register embeddings (e.g. model_instance.add_embedding()).
"""

import random

from django.contrib.auth import get_user_model
from django.test import TestCase

from opencontractserver.annotations.models import Annotation, Note
from opencontractserver.documents.models import Document
from opencontractserver.tests import embedding_fixtures

User = get_user_model()

# We no longer need to directly import Embedding for creation, unless required for other tests
# from opencontractserver.annotations.models import Embedding


def random_vector(dimension: int = 384) -> list[float]:
    """
    Generates a random vector of the specified dimension. By default, 384 floats.
    In practice, for deterministic tests, you might fix the seed or choose exact values.
    """
    return [random.random() for _ in range(dimension)]


def constant_vector(dimension: int = 384, value: float = 0.1) -> list[float]:
    """
    Generates a constant vector of given dimension (default 384).
    Useful to simulate a 'dummy' query vector of the correct dimension.
    """
    return [value] * dimension


class TestEmbeddingSearch(TestCase):
    """
    Validates that we can create embeddings for Documents, Annotations, and Notes
    and query them using our new *search_by_embedding* manager methods.
    Now uses the mixin-based approach to add embeddings (e.g. doc.add_embedding()).
    """

    def setUp(self) -> None:
        """
        In setUp, we create:
          - 2 Documents (doc1, doc2)
          - 2 Annotations (anno1, anno2) each on different Documents
          - 2 Notes (note1, note2) each on different Documents

        Store verified vectors from two providers to exercise provider filtering.
        """
        # Create a test user first
        self.user = User.objects.create_user(
            username="testuser", password="testpass123"
        )

        # Create some "parent" objects
        self.doc1 = Document.objects.create(
            title="Document One", creator=self.user, is_public=True
        )
        self.doc2 = Document.objects.create(
            title="Document Two", creator=self.user, is_public=True
        )

        self.anno1 = Annotation.objects.create(
            document=self.doc1,
            page=1,
            creator=self.user,
            is_public=True,
            raw_text="First annotation text",
        )
        self.anno2 = Annotation.objects.create(
            document=self.doc2,
            page=2,
            creator=self.user,
            is_public=True,
            raw_text="Second annotation text",
        )

        self.note1 = Note.objects.create(
            document=self.doc1,
            creator=self.user,
            is_public=True,
            title="Note #1",
        )
        self.note2 = Note.objects.create(
            document=self.doc2,
            creator=self.user,
            is_public=True,
            title="Note #2",
        )

        # We'll consistently use dimension=384 embeddings.
        dim_384 = 384

        # Store embeddings on doc1 using the primary embedder
        self.doc1.add_embedding(
            embedder_path=embedding_fixtures.PATH,
            vector=random_vector(dim_384),
            configuration=embedding_fixtures.fingerprint(embedding_fixtures.PATH),
        )

        # Store two embeddings on doc2: one with primary, and one with alternate
        self.doc2.add_embedding(
            embedder_path=embedding_fixtures.PATH,
            vector=random_vector(dim_384),
            configuration=embedding_fixtures.fingerprint(embedding_fixtures.PATH),
        )
        self.doc2.add_embedding(
            embedder_path=embedding_fixtures.ALTERNATE_PATH,
            vector=random_vector(dim_384),
            configuration=embedding_fixtures.fingerprint(
                embedding_fixtures.ALTERNATE_PATH
            ),
        )

        # Embeddings for anno1 & anno2, both with primary (just as an example).
        self.anno1.add_embedding(
            embedder_path=embedding_fixtures.PATH,
            vector=random_vector(dim_384),
            configuration=embedding_fixtures.fingerprint(embedding_fixtures.PATH),
        )
        self.anno2.add_embedding(
            embedder_path=embedding_fixtures.PATH,
            vector=random_vector(dim_384),
            configuration=embedding_fixtures.fingerprint(embedding_fixtures.PATH),
        )

        # Embedding for note1 with primary
        self.note1.add_embedding(
            embedder_path=embedding_fixtures.PATH,
            vector=random_vector(dim_384),
            configuration=embedding_fixtures.fingerprint(embedding_fixtures.PATH),
        )
        # Embedding for note2 with alternate
        self.note2.add_embedding(
            embedder_path=embedding_fixtures.ALTERNATE_PATH,
            vector=random_vector(dim_384),
            configuration=embedding_fixtures.fingerprint(
                embedding_fixtures.ALTERNATE_PATH
            ),
        )

    def test_revision_change_filters_before_limit_and_rollback_restores(self):
        from opencontractserver.pipeline.embedders.test_embedder import TestEmbedder
        from opencontractserver.utils.embedding_identity import embedding_configuration

        path = f"{TestEmbedder.__module__}.TestEmbedder"
        vector = constant_vector()
        fingerprint = embedding_configuration(TestEmbedder())
        self.anno1.add_embedding(path, vector, configuration=fingerprint)
        self.anno2.embedding_set.filter(embedder_path=path).update(configuration="")

        def hits():
            return {
                a.pk for a in Annotation.objects.all().search_by_embedding(vector, path)
            }

        self.assertEqual(hits(), {self.anno1.pk})
        with self.settings(EMBEDDING_MODEL_REVISIONS={path: "v2"}):
            self.assertEqual(hits(), set())
            current = embedding_configuration(TestEmbedder())
            self.anno2.add_embedding(
                path, constant_vector(value=0), configuration=current
            )
            self.assertEqual(hits(), set())
            self.anno2.add_embedding(path, vector, configuration=current)
            self.assertEqual(hits(), {self.anno2.pk})
        self.assertEqual(hits(), {self.anno1.pk})

    def test_unresolvable_provider_never_matches_blank_or_stamped_rows(self):
        path = "unknown.provider"
        self.anno1.add_embedding(path, constant_vector())
        self.anno2.add_embedding(path, constant_vector(), configuration="obsolete")
        self.assertEqual(
            Annotation.objects.search_by_embedding(constant_vector(), path), []
        )

    def test_note_edit_invalidates_every_path_and_rejects_stale_publication(self):
        from unittest.mock import patch

        from opencontractserver.pipeline.embedders.test_embedder import TestEmbedder
        from opencontractserver.tasks.embeddings_task import _create_text_embedding

        note = self.note1
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            note.title = "Changed title"
            note.save(update_fields=["title"])
        self.assertFalse(callbacks)
        self.assertTrue(note.embedding_set.exists())
        with patch(
            "opencontractserver.annotations.signals._dispatch_note_embedding"
        ) as dispatch, self.captureOnCommitCallbacks(execute=True):
            note.version_up(new_content="New obligations", author=self.user)
            dispatch.assert_not_called()
        dispatch.assert_called_once_with(note.pk, note.corpus_id)
        self.assertFalse(note.embedding_set.exists())
        self.assertFalse(
            _create_text_embedding(
                note, TestEmbedder(), "other", "Superseded", "note", note.pk
            )
        )
        self.assertFalse(note.embedding_set.exists())
        note.add_embedding("other", constant_vector())
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            note.content = ""
            note.save(update_fields=["content"])
        self.assertFalse(callbacks)
        self.assertFalse(note.embedding_set.exists())

    def test_document_embedding_search(self) -> None:
        """
        Ensures Document.objects.search_by_embedding() returns
        only documents with the requested embedder/dimensions.
        """
        # We'll create a 384-dim query vector
        query_vec = constant_vector(dimension=384, value=0.1)

        # Searching with the primary embedder should return doc1 and doc2
        primary_hits = Document.objects.search_by_embedding(
            query_vector=query_vec,
            embedder_path=embedding_fixtures.PATH,
            top_k=10,
        )
        self.assertIn(self.doc1, primary_hits)
        self.assertIn(self.doc2, primary_hits)

        # Searching with embedding_fixtures.ALTERNATE_PATH should return doc2 but not doc1
        results_other = Document.objects.search_by_embedding(
            query_vector=query_vec,
            embedder_path=embedding_fixtures.ALTERNATE_PATH,
            top_k=10,
        )
        self.assertIn(self.doc2, results_other)
        self.assertNotIn(self.doc1, results_other)

    def test_annotation_embedding_search(self) -> None:
        """
        Ensures we can search annotations via search_by_embedding() if
        the AnnotationQuerySet implements VectorSearchViaEmbeddingMixin.
        """
        query_vec = constant_vector(dimension=384, value=0.2)

        try:
            results = Annotation.objects.search_by_embedding(
                query_vector=query_vec,
                embedder_path=embedding_fixtures.PATH,
                top_k=10,
            )
            self.assertIn(self.anno1, results)
            self.assertIn(self.anno2, results)
        except AttributeError:
            self.skipTest("AnnotationQuerySet does not implement search_by_embedding")

    def test_note_embedding_search(self) -> None:
        """
        Ensures we can search notes by embedding if
        the NoteQuerySet implements VectorSearchViaEmbeddingMixin.
        """
        query_vec = constant_vector(dimension=384, value=0.3)

        try:
            # Searching for primary path
            primary_hits = Note.objects.search_by_embedding(
                query_vector=query_vec,
                embedder_path=embedding_fixtures.PATH,
                top_k=10,
            )
            self.assertIn(self.note1, primary_hits)
            self.assertNotIn(self.note2, primary_hits)

            # Searching for embedding_fixtures.ALTERNATE_PATH
            results_other = Note.objects.search_by_embedding(
                query_vector=query_vec,
                embedder_path=embedding_fixtures.ALTERNATE_PATH,
                top_k=10,
            )
            self.assertIn(self.note2, results_other)
            self.assertNotIn(self.note1, results_other)
        except AttributeError:
            self.skipTest("NoteQuerySet does not implement search_by_embedding")


class TestVectorSearchMixinDimensions(TestCase):
    """
    Tests for the VectorSearchViaEmbeddingMixin._dimension_to_field method
    to ensure all supported vector dimensions are properly mapped.
    """

    def setUp(self):
        """Set up a mixin instance for testing."""
        from opencontractserver.shared.mixins import VectorSearchViaEmbeddingMixin

        # Create a simple class that uses the mixin to test _dimension_to_field
        class TestQuerySet(VectorSearchViaEmbeddingMixin):
            EMBEDDING_RELATED_NAME = "embeddings"

        self.mixin = TestQuerySet()

    def test_dimension_384(self):
        """Test that 384-dimensional vectors map to vector_384 field."""
        result = self.mixin._dimension_to_field(384)
        self.assertEqual(result, "embeddings__vector_384")

    def test_dimension_768(self):
        """Test that 768-dimensional vectors map to vector_768 field."""
        result = self.mixin._dimension_to_field(768)
        self.assertEqual(result, "embeddings__vector_768")

    def test_dimension_1024(self):
        """Test that 1024-dimensional vectors map to vector_1024 field."""
        result = self.mixin._dimension_to_field(1024)
        self.assertEqual(result, "embeddings__vector_1024")

    def test_dimension_1536(self):
        """Test that 1536-dimensional vectors map to vector_1536 field."""
        result = self.mixin._dimension_to_field(1536)
        self.assertEqual(result, "embeddings__vector_1536")

    def test_dimension_3072(self):
        """Test that 3072-dimensional vectors map to vector_3072 field."""
        result = self.mixin._dimension_to_field(3072)
        self.assertEqual(result, "embeddings__vector_3072")

    def test_dimension_4096(self):
        """Test that 4096-dimensional vectors map to vector_4096 field."""
        result = self.mixin._dimension_to_field(4096)
        self.assertEqual(result, "embeddings__vector_4096")

    def test_unsupported_dimension_raises_error(self):
        """Test that unsupported dimensions raise ValueError."""
        with self.assertRaises(ValueError) as context:
            self.mixin._dimension_to_field(512)
        self.assertIn("Unsupported embedding dimension", str(context.exception))

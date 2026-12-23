"""The portable primitives executed against a real lite SQLite database."""

from typing import Any

from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, transaction
from django.test import TestCase

from opencontractserver.annotations.models import Annotation, Embedding, Note
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.lite.bootstrap import (
    _install_one_corpus_per_document_triggers,
)
from opencontractserver.research.models import ResearchReport
from opencontractserver.shared.db_portability import (
    ArraySubquery,
    VectorNorm,
    full_text_q,
    rank_any_term_matches,
)
from opencontractserver.tests import embedding_fixtures
from opencontractserver.tests.lite import requires_sqlite

pytestmark = requires_sqlite

User = get_user_model()


class _Fixtures(TestCase):
    user: Any
    document: Document

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="lite-user", password="x")
        cls.document = Document.objects.create(title="Lease", creator=cls.user)

    def annotation(self, raw_text, modalities=("TEXT",)):
        return Annotation.objects.create(
            document=self.document,
            page=1,
            creator=self.user,
            raw_text=raw_text,
            content_modalities=list(modalities),
        )


class ArrayFieldOnSqliteTests(_Fixtures):
    def test_round_trip_and_lookups(self):
        text = self.annotation("a", ["TEXT"])
        both = self.annotation("b", ["TEXT", "IMAGE"])
        empty = self.annotation("c", [])

        self.assertEqual(
            Annotation.objects.get(pk=both.pk).content_modalities, ["TEXT", "IMAGE"]
        )
        self.assertEqual(Annotation.objects.get(pk=empty.pk).content_modalities, [])

        contains = Annotation.objects.filter
        self.assertCountEqual(
            contains(content_modalities__contains=["TEXT"]), [text, both]
        )
        self.assertCountEqual(contains(content_modalities__contains=["IMAGE"]), [both])
        self.assertCountEqual(
            contains(content_modalities__contains=["IMAGE", "TEXT"]), [both]
        )
        self.assertCountEqual(
            contains(content_modalities__contains=[]), [text, both, empty]
        )
        self.assertCountEqual(contains(content_modalities=["TEXT"]), [text])
        self.assertCountEqual(contains(content_modalities=[]), [empty])
        self.assertCountEqual(
            Annotation.objects.exclude(content_modalities__contains=["IMAGE"]),
            [text, empty],
        )

    def test_bulk_create_writes_arrays(self):
        """The parsers save annotations with bulk_create; the PostgreSQL field
        puts a ``::varchar(20)[]`` cast on that INSERT."""
        Annotation.objects.bulk_create(
            [
                Annotation(
                    document=self.document,
                    page=1,
                    creator=self.user,
                    raw_text=f"bulk {i}",
                    content_modalities=["TEXT"],
                )
                for i in range(3)
            ]
        )
        self.assertEqual(
            Annotation.objects.filter(content_modalities__contains=["TEXT"]).count(), 3
        )

    def test_overlap_with_values_and_with_the_rows_of_a_query(self):
        corpus = Corpus.objects.create(title="Leases", creator=self.user)
        other = Document.objects.create(title="Deed", creator=self.user)
        lease, both, neither = (
            ResearchReport.objects.create(
                corpus=corpus, creator=self.user, prompt="?", cited_document_ids=ids
            )
            for ids in (
                [self.document.pk],
                [self.document.pk, other.pk],
                [],
            )
        )
        reports = ResearchReport._base_manager
        overlap = reports.filter
        self.assertCountEqual(
            overlap(cited_document_ids__overlap=[other.pk, 10**9]), [both]
        )
        self.assertCountEqual(overlap(cited_document_ids__overlap=[]), [])

        documents = Document._base_manager
        titled = ArraySubquery(documents.filter(title="Lease").values("pk"))
        nothing = ArraySubquery(documents.none().values("pk"))
        self.assertCountEqual(
            overlap(cited_document_ids__overlap=titled), [lease, both]
        )
        self.assertCountEqual(
            reports.exclude(cited_document_ids__overlap=titled), [neither]
        )
        self.assertCountEqual(
            reports.exclude(cited_document_ids__overlap=nothing),
            [lease, both, neither],
        )


class JsonContainsOnSqliteTests(_Fixtures):
    def test_contains_finds_an_entry_in_a_list_of_objects(self):
        corpus = Corpus.objects.create(title="Leases", creator=self.user)
        searched, _ = (
            ResearchReport.objects.create(
                corpus=corpus,
                creator=self.user,
                prompt="?",
                tool_call_log=[{"tool": tool, "args": {"q": "rent"}}],
            )
            for tool in ("search_across_group", "similarity_search")
        )
        found = ResearchReport._base_manager.filter(
            tool_call_log__contains=[{"tool": "search_across_group"}]
        )
        self.assertCountEqual(found, [searched])


class VectorsOnSqliteTests(_Fixtures):
    EMBEDDER = embedding_fixtures.PATH

    def embed(self, annotation, vector):
        annotation.add_embedding(
            embedder_path=self.EMBEDDER,
            vector=vector,
            configuration=embedding_fixtures.fingerprint(self.EMBEDDER),
        )

    def test_vectors_round_trip_as_float32(self):
        annotation = self.annotation("indemnity")
        self.embed(annotation, [0.25] * 384)
        stored = Embedding.objects.get(annotation=annotation).vector_384
        self.assertEqual(stored.dtype.name, "float32")
        self.assertEqual(stored.shape, (384,))
        self.assertAlmostEqual(float(stored[0]), 0.25)

    def test_search_orders_by_cosine_distance(self):
        def unit(index):
            vector = [0.0] * 384
            vector[index] = 1.0
            return vector

        near, far = self.annotation("near"), self.annotation("far")
        self.embed(near, unit(0))
        self.embed(far, unit(1))
        query = unit(0)
        query[1] = 0.2

        results = Annotation.objects.search_by_embedding(query, self.EMBEDDER, top_k=2)
        self.assertEqual([a.pk for a in results], [near.pk, far.pk])
        self.assertGreater(results[0].similarity_score, results[1].similarity_score)
        self.assertEqual(
            len(Annotation.objects.search_by_embedding(query, self.EMBEDDER, top_k=1)),
            1,
        )

    def test_vector_norm_separates_zero_vectors(self):
        zero, real = self.annotation("zero"), self.annotation("real")
        self.embed(zero, [0.0] * 384)
        self.embed(real, [0.5] * 384)
        nonzero = Embedding.objects.annotate(norm=VectorNorm("vector_384")).filter(
            norm__gt=0
        )
        self.assertEqual([e.annotation_id for e in nonzero], [real.pk])


class FullTextFallbackOnSqliteTests(_Fixtures):
    def test_every_term_must_match(self):
        both = self.annotation("The Tenant shall pay rent monthly")
        self.annotation("The Landlord shall insure the premises")
        matches = Annotation.objects.filter(
            full_text_q("tenant RENT", text_fields=("raw_text",))
        )
        self.assertEqual(list(matches), [both])

    def test_stop_words_alone_match_nothing(self):
        self.annotation("the of and")
        self.assertFalse(
            Annotation.objects.filter(
                full_text_q("the of", text_fields=("raw_text",))
            ).exists()
        )

    def test_any_term_ranking_prefers_more_matches(self):
        two = self.annotation("termination for convenience with notice")
        one = self.annotation("notice address")
        self.annotation("governing law")
        ranked = list(
            rank_any_term_matches(
                Annotation.objects.all(),
                "termination notice",
                text_fields=("raw_text",),
            )
        )
        self.assertEqual([a.pk for a in ranked], [two.pk, one.pk])
        self.assertEqual([a.text_rank for a in ranked], [2, 1])

    def test_searches_across_several_text_fields(self):
        note = Note.objects.create(
            title="Renewal",
            content="auto-renews yearly",
            creator=self.user,
            document=self.document,
        )
        matches = Note.objects.filter(
            full_text_q("renewal yearly", text_fields=("title", "content"))
        )
        self.assertEqual(list(matches), [note])


class CaseInsensitiveSearchOnSqliteTests(_Fixtures):
    def test_letters_outside_ascii_match_in_either_case(self):
        """SQLite's own LIKE folds the case of ASCII letters only."""
        french = self.annotation("Le bailleur est CRÉÉ par décret")
        found = Annotation.objects.filter
        self.assertEqual(list(found(raw_text__icontains="créé")), [french])
        self.assertEqual(list(found(raw_text__icontains="DÉCRET")), [french])
        self.assertEqual(list(found(raw_text__istartswith="le BAIL")), [french])
        self.assertFalse(found(raw_text__icontains="100%").exists())


class NullEqualUniqueConstraintOnSqliteTests(_Fixtures):
    """Evidence rows are deduplicated by a constraint where NULL equals NULL."""

    def _evidence(self, text="Rent is due monthly", **fields):
        return Annotation.objects.create(
            document=self.document,
            page=1,
            creator=self.user,
            raw_text=text,
            annotation_type="TOKEN_LABEL",
            is_grounding_source=True,
            **fields,
        )

    def test_the_same_evidence_is_refused_though_its_other_columns_are_null(self):
        self._evidence()
        with self.assertRaises(IntegrityError), transaction.atomic():
            self._evidence()

    def test_different_evidence_and_ordinary_annotations_are_not(self):
        self._evidence()
        self._evidence("Rent is due weekly")
        for _ in range(2):
            self.annotation("Rent is due monthly")
        self.assertEqual(Annotation.objects.count(), 4)


class OneCorpusPerDocumentOnSqliteTests(_Fixtures):
    """The trigger that stands in for PostgreSQL's exclusion constraint."""

    def setUp(self):
        _install_one_corpus_per_document_triggers(connection)
        self.first = Corpus.objects.create(title="First", creator=self.user)
        self.second = Corpus.objects.create(title="Second", creator=self.user)

    def _path(self, corpus, path="/lease.pdf", **extra):
        return DocumentPath.objects.create(
            document=self.document,
            corpus=corpus,
            path=path,
            version_number=1,
            creator=self.user,
            **extra,
        )

    def test_second_corpus_for_the_same_document_is_refused(self):
        self._path(self.first)
        with self.assertRaisesMessage(IntegrityError, "one_corpus_per_document"):
            with transaction.atomic():
                self._path(self.second)

    def test_more_paths_in_the_same_corpus_are_fine(self):
        first = self._path(self.first)
        first.is_current = False
        first.save()
        self._path(self.first, path="/renamed.pdf")
        self.assertEqual(DocumentPath.objects.filter(document=self.document).count(), 2)

    def test_moving_an_existing_path_to_another_corpus_is_refused(self):
        self._path(self.first)
        other = self._path(self.first, path="/copy.pdf", is_current=False)
        other.corpus = self.second
        with self.assertRaisesMessage(IntegrityError, "one_corpus_per_document"):
            with transaction.atomic():
                other.save()

    def test_installing_twice_is_harmless(self):
        _install_one_corpus_per_document_triggers(connection)

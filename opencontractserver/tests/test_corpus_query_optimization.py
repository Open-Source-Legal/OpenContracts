"""
Tests for GraphQL corpus query optimization (documentCount and annotationCount fields).

Tests cover:
1. documentCount field returns correct count
2. annotationCount field returns correct count
3. Label counts are correctly passed to LabelSet
4. Query uses annotations rather than N+1 queries
"""

from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.http import HttpRequest
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext

from config.graphql.schema import schema
from config.graphql.testing import Client
from opencontractserver.annotations.models import Annotation, AnnotationLabel, LabelSet
from opencontractserver.annotations.services.annotation_service import AnnotationService
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.shared.services.authorization.annotations import (
    attached_corpus_annotations,
)
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id


class TestCorpusDocumentCountField(TestCase):
    """Test the documentCount field on CorpusType."""

    user: User
    corpus: Corpus
    doc1: Document
    doc2: Document
    doc3: Document
    empty_corpus: Corpus
    factory: RequestFactory
    request: HttpRequest
    graphene_client: Client

    @classmethod
    def setUpTestData(cls):
        """Create test data."""
        cls.user = User.objects.create_user(
            username="test_user",
            password="testpass123",
            email="test@test.com",
        )

        # Create a corpus
        cls.corpus = Corpus.objects.create(
            title="Test Corpus",
            creator=cls.user,
            is_public=True,
        )

        # Create documents and add them to corpus via DocumentPath
        cls.doc1 = Document.objects.create(
            title="Document 1",
            creator=cls.user,
        )
        cls.doc2 = Document.objects.create(
            title="Document 2",
            creator=cls.user,
        )
        cls.doc3 = Document.objects.create(
            title="Document 3",
            creator=cls.user,
        )

        # Add documents to corpus via DocumentPath
        DocumentPath.objects.create(
            document=cls.doc1,
            corpus=cls.corpus,
            path="/doc1.pdf",
            version_number=1,
            is_current=True,
            is_deleted=False,
            creator=cls.user,
        )
        DocumentPath.objects.create(
            document=cls.doc2,
            corpus=cls.corpus,
            path="/doc2.pdf",
            version_number=1,
            is_current=True,
            is_deleted=False,
            creator=cls.user,
        )
        # doc3 is deleted - should not count
        DocumentPath.objects.create(
            document=cls.doc3,
            corpus=cls.corpus,
            path="/doc3.pdf",
            version_number=1,
            is_current=True,
            is_deleted=True,
            creator=cls.user,
        )

        # Create an empty corpus for testing zero count
        cls.empty_corpus = Corpus.objects.create(
            title="Empty Corpus",
            creator=cls.user,
            is_public=True,
        )

    def setUp(self):
        """Set up test client."""
        self.factory = RequestFactory()
        self.request = self.factory.get("/graphql")
        self.request.user = self.user
        self.graphene_client = Client(schema, context_value=self.request)

    def test_document_count_returns_correct_count(self):
        """Test that documentCount returns the correct number of active documents."""
        corpus_gid = to_global_id("CorpusType", self.corpus.id)

        query = """
            query GetCorpus($id: ID!) {
                corpus(id: $id) {
                    id
                    title
                    documentCount
                }
            }
        """

        result = self.graphene_client.execute(query, variables={"id": corpus_gid})

        self.assertIsNone(
            result.get("errors"), f"GraphQL errors: {result.get('errors')}"
        )

        corpus = result["data"]["corpus"]
        self.assertEqual(corpus["title"], "Test Corpus")
        # Should be 2 (doc1 and doc2), not 3 (doc3 is deleted)
        self.assertEqual(corpus["documentCount"], 2)

    def test_document_count_returns_zero_for_empty_corpus(self):
        """Test that documentCount returns 0 for corpus with no documents."""
        corpus_gid = to_global_id("CorpusType", self.empty_corpus.id)

        query = """
            query GetCorpus($id: ID!) {
                corpus(id: $id) {
                    id
                    title
                    documentCount
                }
            }
        """

        result = self.graphene_client.execute(query, variables={"id": corpus_gid})

        self.assertIsNone(
            result.get("errors"), f"GraphQL errors: {result.get('errors')}"
        )

        corpus = result["data"]["corpus"]
        self.assertEqual(corpus["title"], "Empty Corpus")
        self.assertEqual(corpus["documentCount"], 0)

    def test_document_count_in_list_query(self):
        """Test that documentCount works in corpuses list query."""
        query = """
            query {
                corpuses {
                    edges {
                        node {
                            id
                            title
                            documentCount
                        }
                    }
                }
            }
        """

        result = self.graphene_client.execute(query)

        self.assertIsNone(
            result.get("errors"), f"GraphQL errors: {result.get('errors')}"
        )

        edges = result["data"]["corpuses"]["edges"]
        # Find our test corpuses
        corpuses_by_title = {edge["node"]["title"]: edge["node"] for edge in edges}

        self.assertIn("Test Corpus", corpuses_by_title)
        self.assertIn("Empty Corpus", corpuses_by_title)

        self.assertEqual(corpuses_by_title["Test Corpus"]["documentCount"], 2)
        self.assertEqual(corpuses_by_title["Empty Corpus"]["documentCount"], 0)


class TestCorpusAnnotationCountField(TestCase):
    """Test the annotationCount field on CorpusType."""

    user: User
    label: AnnotationLabel
    corpus: Corpus
    doc1: Document
    doc2: Document
    doc3: Document
    empty_corpus: Corpus
    factory: RequestFactory
    request: HttpRequest
    graphene_client: Client

    @classmethod
    def setUpTestData(cls):
        """Create test data with documents and annotations."""
        cls.user = User.objects.create_user(
            username="annot_count_user",
            password="testpass123",
            email="annot_count@test.com",
        )

        # Create annotation labels
        cls.label = AnnotationLabel.objects.create(
            text="Test Label",
            label_type="SPAN_LABEL",
            creator=cls.user,
        )

        # Create a corpus
        cls.corpus = Corpus.objects.create(
            title="Annotated Corpus",
            creator=cls.user,
            is_public=True,
        )

        # Create documents and add them to corpus
        cls.doc1 = Document.objects.create(title="ADoc 1", creator=cls.user)
        cls.doc2 = Document.objects.create(title="ADoc 2", creator=cls.user)
        cls.doc3 = Document.objects.create(title="ADoc 3 (deleted)", creator=cls.user)

        DocumentPath.objects.create(
            document=cls.doc1,
            corpus=cls.corpus,
            path="/adoc1.pdf",
            version_number=1,
            is_current=True,
            is_deleted=False,
            creator=cls.user,
        )
        DocumentPath.objects.create(
            document=cls.doc2,
            corpus=cls.corpus,
            path="/adoc2.pdf",
            version_number=1,
            is_current=True,
            is_deleted=False,
            creator=cls.user,
        )
        # doc3 is in a deleted path — annotations on it should not count
        DocumentPath.objects.create(
            document=cls.doc3,
            corpus=cls.corpus,
            path="/adoc3.pdf",
            version_number=1,
            is_current=True,
            is_deleted=True,
            creator=cls.user,
        )

        # Create annotations on active documents
        for i in range(3):
            Annotation.objects.create(
                document=cls.doc1,
                annotation_label=cls.label,
                creator=cls.user,
                raw_text=f"annotation {i} on doc1",
                page=0,
            )
        for i in range(2):
            Annotation.objects.create(
                document=cls.doc2,
                annotation_label=cls.label,
                creator=cls.user,
                raw_text=f"annotation {i} on doc2",
                page=0,
            )
        # Annotation on deleted document — should not count
        Annotation.objects.create(
            document=cls.doc3,
            annotation_label=cls.label,
            creator=cls.user,
            raw_text="annotation on deleted doc",
            page=0,
        )

        # Create an empty corpus
        cls.empty_corpus = Corpus.objects.create(
            title="Empty Annotated Corpus",
            creator=cls.user,
            is_public=True,
        )

    def setUp(self):
        """Set up test client."""
        self.factory = RequestFactory()
        self.request = self.factory.get("/graphql")
        self.request.user = self.user
        self.graphene_client = Client(schema, context_value=self.request)

    def test_annotation_count_returns_correct_count(self):
        """Test that annotationCount returns the correct number for a single corpus."""
        corpus_gid = to_global_id("CorpusType", self.corpus.id)

        query = """
            query GetCorpus($id: ID!) {
                corpus(id: $id) {
                    id
                    title
                    annotationCount
                }
            }
        """

        result = self.graphene_client.execute(query, variables={"id": corpus_gid})

        self.assertIsNone(
            result.get("errors"), f"GraphQL errors: {result.get('errors')}"
        )

        corpus = result["data"]["corpus"]
        self.assertEqual(corpus["title"], "Annotated Corpus")
        # 3 on doc1 + 2 on doc2 = 5 (doc3 is deleted so its annotation excluded)
        self.assertEqual(corpus["annotationCount"], 5)

    def test_annotation_count_returns_zero_for_empty_corpus(self):
        """Test that annotationCount returns 0 for corpus with no documents."""
        corpus_gid = to_global_id("CorpusType", self.empty_corpus.id)

        query = """
            query GetCorpus($id: ID!) {
                corpus(id: $id) {
                    id
                    title
                    annotationCount
                }
            }
        """

        result = self.graphene_client.execute(query, variables={"id": corpus_gid})

        self.assertIsNone(
            result.get("errors"), f"GraphQL errors: {result.get('errors')}"
        )

        corpus = result["data"]["corpus"]
        self.assertEqual(corpus["title"], "Empty Annotated Corpus")
        self.assertEqual(corpus["annotationCount"], 0)

    def test_annotation_count_in_list_query(self):
        """Test that annotationCount works in corpuses list query (uses subquery)."""
        query = """
            query {
                corpuses {
                    edges {
                        node {
                            id
                            title
                            annotationCount
                        }
                    }
                }
            }
        """

        result = self.graphene_client.execute(query)

        self.assertIsNone(
            result.get("errors"), f"GraphQL errors: {result.get('errors')}"
        )

        edges = result["data"]["corpuses"]["edges"]
        corpuses_by_title = {edge["node"]["title"]: edge["node"] for edge in edges}

        self.assertIn("Annotated Corpus", corpuses_by_title)
        self.assertIn("Empty Annotated Corpus", corpuses_by_title)

        self.assertEqual(corpuses_by_title["Annotated Corpus"]["annotationCount"], 5)
        self.assertEqual(
            corpuses_by_title["Empty Annotated Corpus"]["annotationCount"], 0
        )

    def test_both_counts_in_list_query(self):
        """Test that documentCount and annotationCount work together."""
        query = """
            query {
                corpuses {
                    edges {
                        node {
                            id
                            title
                            documentCount
                            annotationCount
                        }
                    }
                }
            }
        """

        result = self.graphene_client.execute(query)

        self.assertIsNone(
            result.get("errors"), f"GraphQL errors: {result.get('errors')}"
        )

        edges = result["data"]["corpuses"]["edges"]
        corpuses_by_title = {edge["node"]["title"]: edge["node"] for edge in edges}

        annotated = corpuses_by_title["Annotated Corpus"]
        self.assertEqual(annotated["documentCount"], 2)
        self.assertEqual(annotated["annotationCount"], 5)


class TestLabelSetCountOptimization(TestCase):
    """Test that LabelSet counts are efficiently resolved via corpus annotations."""

    user: User
    label_set: LabelSet
    doc_labels: list[AnnotationLabel]
    span_labels: list[AnnotationLabel]
    token_labels: list[AnnotationLabel]
    corpus: Corpus
    factory: RequestFactory
    request: HttpRequest
    graphene_client: Client

    @classmethod
    def setUpTestData(cls):
        """Create test data."""
        cls.user = User.objects.create_user(
            username="label_test_user",
            password="testpass123",
            email="label@test.com",
        )

        # Create a label set with various label types
        cls.label_set = LabelSet.objects.create(
            title="Test Label Set",
            creator=cls.user,
        )

        # Create labels of different types
        cls.doc_labels = []
        for i in range(3):
            label = AnnotationLabel.objects.create(
                text=f"Doc Label {i}",
                label_type="DOC_TYPE_LABEL",
                creator=cls.user,
            )
            label.included_in_labelsets.add(cls.label_set)
            cls.doc_labels.append(label)

        cls.span_labels = []
        for i in range(5):
            label = AnnotationLabel.objects.create(
                text=f"Span Label {i}",
                label_type="SPAN_LABEL",
                creator=cls.user,
            )
            label.included_in_labelsets.add(cls.label_set)
            cls.span_labels.append(label)

        cls.token_labels = []
        for i in range(2):
            label = AnnotationLabel.objects.create(
                text=f"Token Label {i}",
                label_type="TOKEN_LABEL",
                creator=cls.user,
            )
            label.included_in_labelsets.add(cls.label_set)
            cls.token_labels.append(label)

        # Create a corpus with this label set
        cls.corpus = Corpus.objects.create(
            title="Labeled Corpus",
            creator=cls.user,
            is_public=True,
            label_set=cls.label_set,
        )

    def setUp(self):
        """Set up test client."""
        self.factory = RequestFactory()
        self.request = self.factory.get("/graphql")
        self.request.user = self.user
        self.graphene_client = Client(schema, context_value=self.request)

    def test_label_counts_in_corpus_list_query(self):
        """Test that label counts are correctly returned in corpus list query."""
        query = """
            query {
                corpuses {
                    edges {
                        node {
                            id
                            title
                            labelSet {
                                id
                                title
                                docLabelCount
                                spanLabelCount
                                tokenLabelCount
                            }
                        }
                    }
                }
            }
        """

        result = self.graphene_client.execute(query)

        self.assertIsNone(
            result.get("errors"), f"GraphQL errors: {result.get('errors')}"
        )

        edges = result["data"]["corpuses"]["edges"]
        # Find our labeled corpus
        labeled_corpus = None
        for edge in edges:
            if edge["node"]["title"] == "Labeled Corpus":
                labeled_corpus = edge["node"]
                break

        self.assertIsNotNone(
            labeled_corpus, "Labeled Corpus not found in query results"
        )
        assert labeled_corpus is not None
        self.assertIsNotNone(labeled_corpus["labelSet"], "LabelSet should not be None")

        label_set = labeled_corpus["labelSet"]
        self.assertEqual(label_set["title"], "Test Label Set")
        self.assertEqual(label_set["docLabelCount"], 3)
        self.assertEqual(label_set["spanLabelCount"], 5)
        self.assertEqual(label_set["tokenLabelCount"], 2)


class TestCorpusBySlugsCounts(TestCase):
    """Test that corpusBySlugs resolver annotates count subqueries."""

    user: User
    corpus: Corpus
    doc1: Document
    doc2: Document
    factory: RequestFactory
    request: HttpRequest
    graphene_client: Client

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username="slug_count_user",
            password="testpass123",
            email="slug_count@test.com",
        )

        cls.corpus = Corpus.objects.create(
            title="Slug Corpus",
            creator=cls.user,
            is_public=True,
        )

        cls.doc1 = Document.objects.create(title="SDoc 1", creator=cls.user)
        cls.doc2 = Document.objects.create(title="SDoc 2", creator=cls.user)

        DocumentPath.objects.create(
            document=cls.doc1,
            corpus=cls.corpus,
            path="/sdoc1.pdf",
            version_number=1,
            is_current=True,
            is_deleted=False,
            creator=cls.user,
        )
        DocumentPath.objects.create(
            document=cls.doc2,
            corpus=cls.corpus,
            path="/sdoc2.pdf",
            version_number=1,
            is_current=True,
            is_deleted=False,
            creator=cls.user,
        )

        label = AnnotationLabel.objects.create(
            text="Slug Label",
            label_type="SPAN_LABEL",
            creator=cls.user,
        )
        for i in range(4):
            Annotation.objects.create(
                document=cls.doc1,
                annotation_label=label,
                creator=cls.user,
                raw_text=f"annot {i}",
                page=0,
            )

    def setUp(self):
        self.factory = RequestFactory()
        self.request = self.factory.get("/graphql")
        self.request.user = self.user
        self.graphene_client = Client(schema, context_value=self.request)

    def test_corpus_by_slugs_returns_document_count(self):
        """corpusBySlugs should return efficient documentCount."""
        query = """
            query ($userSlug: String!, $corpusSlug: String!) {
                corpusBySlugs(userSlug: $userSlug, corpusSlug: $corpusSlug) {
                    id
                    title
                    documentCount
                }
            }
        """
        result = self.graphene_client.execute(
            query,
            variables={
                "userSlug": self.user.slug,
                "corpusSlug": self.corpus.slug,
            },
        )
        self.assertIsNone(
            result.get("errors"), f"GraphQL errors: {result.get('errors')}"
        )
        corpus = result["data"]["corpusBySlugs"]
        self.assertEqual(corpus["documentCount"], 2)

    def test_corpus_by_slugs_returns_annotation_count(self):
        """corpusBySlugs should return efficient annotationCount."""
        query = """
            query ($userSlug: String!, $corpusSlug: String!) {
                corpusBySlugs(userSlug: $userSlug, corpusSlug: $corpusSlug) {
                    id
                    title
                    annotationCount
                }
            }
        """
        result = self.graphene_client.execute(
            query,
            variables={
                "userSlug": self.user.slug,
                "corpusSlug": self.corpus.slug,
            },
        )
        self.assertIsNone(
            result.get("errors"), f"GraphQL errors: {result.get('errors')}"
        )
        corpus = result["data"]["corpusBySlugs"]
        self.assertEqual(corpus["annotationCount"], 4)


class TestCorpusQueryEfficiency(TestCase):
    """
    Test that corpus queries use subqueries/annotations instead of N+1 queries.

    Uses assertNumQueries to verify query count stays constant regardless of data size.
    """

    user: User
    corpuses: list[Corpus]
    factory: RequestFactory
    request: HttpRequest
    graphene_client: Client

    @classmethod
    def setUpTestData(cls):
        """Create test data with multiple corpuses to test N+1 prevention."""
        cls.user = User.objects.create_user(
            username="efficiency_user",
            password="testpass123",
            email="efficiency@test.com",
        )

        # Create multiple corpuses with documents and annotations
        cls.corpuses = []
        for i in range(5):
            corpus = Corpus.objects.create(
                title=f"Efficiency Corpus {i}",
                creator=cls.user,
                is_public=True,
            )
            cls.corpuses.append(corpus)

            # Create documents for each corpus
            for j in range(3):
                doc = Document.objects.create(
                    title=f"Efficiency Doc {i}-{j}",
                    creator=cls.user,
                )
                DocumentPath.objects.create(
                    document=doc,
                    corpus=corpus,
                    path=f"/eff_doc_{i}_{j}.pdf",
                    version_number=1,
                    is_current=True,
                    is_deleted=False,
                    creator=cls.user,
                )

                # Create annotations for each document
                label = AnnotationLabel.objects.create(
                    text=f"Eff Label {i}-{j}",
                    label_type="SPAN_LABEL",
                    creator=cls.user,
                )
                for k in range(2):
                    Annotation.objects.create(
                        document=doc,
                        annotation_label=label,
                        creator=cls.user,
                        raw_text=f"eff annot {i}-{j}-{k}",
                        page=0,
                    )

    def setUp(self):
        """Set up test client."""
        self.factory = RequestFactory()
        self.request = self.factory.get("/graphql")
        self.request.user = self.user
        self.graphene_client = Client(schema, context_value=self.request)

    def test_corpuses_list_query_no_n_plus_1_for_counts(self):
        """
        Verify corpuses list query uses constant number of queries for counts.

        With N+1 problem, query count would scale with corpus count.
        With subquery optimization, query count stays constant.
        """
        other = User.objects.create_user(username="private_corpus_owner")
        hidden = Corpus.objects.create(
            title="Private corpus", creator=other, is_public=False
        )
        query = """
            query {
                corpuses {
                    edges {
                        node {
                            id
                            title
                            documentCount
                            annotationCount
                        }
                    }
                }
            }
        """

        # First run to warm up any caches
        self.graphene_client.execute(query)

        # Page with document/annotation counts, category prefetch. Direct and group
        # READ grants are subqueries in the first. Nothing asks for ``totalCount``.
        with self.assertNumQueries(2):
            result = self.graphene_client.execute(query)

        self.assertIsNone(
            result.get("errors"), f"GraphQL errors: {result.get('errors')}"
        )

        edges = result["data"]["corpuses"]["edges"]
        self.assertNotIn(
            to_global_id("CorpusType", hidden.pk), [e["node"]["id"] for e in edges]
        )
        # Verify we got all our test corpuses
        efficiency_corpuses = [
            e for e in edges if e["node"]["title"].startswith("Efficiency Corpus")
        ]
        self.assertEqual(len(efficiency_corpuses), 5)

        # Verify counts are populated (not None)
        for edge in efficiency_corpuses:
            self.assertIsNotNone(edge["node"]["documentCount"])
            self.assertIsNotNone(edge["node"]["annotationCount"])
            # Each corpus should have 3 documents and 6 annotations (3 docs * 2 annots)
            self.assertEqual(edge["node"]["documentCount"], 3)
            self.assertEqual(edge["node"]["annotationCount"], 6)


class TestCorpusListCounts(TestCase):
    """Counts of a corpus list: only those asked for, and the rows the badges show."""

    owner: User
    reader: User
    corpus: Corpus
    other: Corpus
    empty: Corpus
    shared: Document
    private: Document
    removed: Document
    elsewhere: Document

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username="counts_owner")
        cls.reader = User.objects.create_user(username="counts_reader")
        cls.corpus, cls.other, cls.empty = (
            Corpus.objects.create(title=title, creator=cls.owner, is_public=True)
            for title in ("Counted", "Other", "Empty")
        )
        cls.shared, cls.private, cls.removed, cls.elsewhere = (
            Document.objects.create(title=title, creator=cls.owner, is_public=public)
            for title, public in (
                ("a", True),
                ("b", False),
                ("c", True),
                ("d", True),
            )
        )
        cls.path(cls.shared, "/a.pdf")
        cls.path(cls.shared, "/folder/a.pdf")  # Two places, one document
        cls.path(cls.elsewhere, "/d.pdf", corpus=cls.other)
        cls.path(cls.private, "/b.pdf")
        cls.path(cls.removed, "/c.pdf", is_deleted=True)

        for document in (cls.shared, cls.private, cls.removed, cls.elsewhere):
            for corpus in (cls.corpus, cls.other, None):
                for structural in (True, False):
                    Annotation.objects.create(
                        document=document,
                        corpus=corpus,
                        structural=structural,
                        creator=cls.owner,
                    )

    @classmethod
    def path(cls, document, path, corpus=None, is_deleted=False):
        DocumentPath.objects.create(
            document=document,
            corpus=corpus or cls.corpus,
            path=path,
            version_number=1,
            is_current=True,
            is_deleted=is_deleted,
            creator=cls.owner,
        )

    def listed(self, user, fields):
        request = RequestFactory().get("/graphql")
        request.user = user
        with CaptureQueriesContext(connection) as queries:
            result = Client(schema, context_value=request).execute(
                "query { corpuses { edges { node { id %s } } } }" % fields
            )
        self.assertIsNone(result.get("errors"))
        nodes = {
            e["node"]["id"]: e["node"] for e in result["data"]["corpuses"]["edges"]
        }
        return nodes, " ".join(query["sql"] for query in queries)

    def test_the_count_is_of_the_rows_that_the_badges_show(self):
        expected = {
            self.owner: {self.corpus: 8, self.other: 4, self.empty: 0},
            self.reader: {self.corpus: 7, self.other: 4, self.empty: 0},
            AnonymousUser(): {self.corpus: 7, self.other: 4, self.empty: 0},
        }
        for user, counts in expected.items():
            nodes, _ = self.listed(user, "annotationCount")
            for corpus, count in counts.items():
                with self.subTest(user=str(user), corpus=corpus.title):
                    shown = attached_corpus_annotations(user, corpus.pk).distinct()
                    self.assertEqual(shown.count(), count)
                    self.assertEqual(
                        AnnotationService.count_attached(user, corpus.pk), count
                    )
                    node = nodes[to_global_id("CorpusType", corpus.pk)]
                    self.assertEqual(node["annotationCount"], count)

    def test_nothing_is_counted_that_was_not_asked_for(self):
        tables = {
            "annotationCount": "annotations_annotation",
            "documentCount": "documents_documentpath",
            "labelSet { id }": "annotations_labelset_annotation_labels",
        }
        for asked in ("title", *tables):
            _, sql = self.listed(self.owner, asked)
            for field, table in tables.items():
                if (asked, field) == ("annotationCount", "documentCount"):
                    continue  # It looks up the documents of the corpus too.
                with self.subTest(asked=asked, field=field):
                    self.assertEqual(f'"{table}"' in sql, field == asked)

    def test_a_count_in_a_fragment_or_under_another_name_is_asked_for(self):
        fields = "... on CorpusType { marks: annotationCount files: documentCount }"
        nodes, _ = self.listed(self.owner, fields)
        node = nodes[to_global_id("CorpusType", self.corpus.pk)]
        self.assertEqual((node["marks"], node["files"]), (8, 2))

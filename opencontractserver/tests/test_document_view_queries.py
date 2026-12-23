"""Opening a document reads its reviews and relationships once, not per row."""

from walls.shortcuts import assign_perm

from opencontractserver.analyzer.models import Analysis, Analyzer, GremlinEngine
from opencontractserver.annotations.models import (
    TOKEN_LABEL,
    Annotation,
    AnnotationLabel,
    Relationship,
    StructuralAnnotationSet,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.feedback.models import UserFeedback
from opencontractserver.tests.test_graphql_page_batching import QueryCounter
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id

REVIEWED = """
  rawText
  feedbackCount
  userFeedback(last: 1) { totalCount edges { node { approved comment } } }
"""

DOCUMENT = f"""
  query ($id: ID!, $corpus: ID!, $text: String) {{
    document(id: $id, corpusId: $corpus) {{
      allAnnotations(corpusId: $corpus) {{ {REVIEWED} }}
      allRelationships(corpusId: $corpus) {{
        sourceAnnotations {{ totalCount edges {{ node {{ rawText }} }} }}
        targetAnnotations(rawText_Contains: $text) {{ edges {{ node {{ rawText }} }} }}
      }}
    }}
  }}
"""

ANALYSIS = f"""
  query ($id: ID!) {{ analysis(id: $id) {{ fullAnnotationList {{ {REVIEWED} }} }} }}
"""

ANNOTATIONS = """
  query ($first: Int) {
    annotations(first: $first) { edges { node { rawText feedbackCount } } }
  }
"""


def texts(connection):
    return [edge["node"]["rawText"] for edge in connection["edges"]]


class DocumentViewTests(QueryCounter):
    owner: User
    reader: User
    corpus: Corpus
    label: AnnotationLabel

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username="owner", password="x")
        cls.reader = User.objects.create_user(username="reader", password="x")
        cls.corpus = Corpus.objects.create(title="Leases", creator=cls.owner)
        assign_perm("read_corpus", cls.reader, cls.corpus)
        cls.label = AnnotationLabel.objects.create(
            text="Clause", label_type=TOKEN_LABEL, creator=cls.owner
        )

    def document(self, clauses, **source):
        """A document with ``clauses`` annotations, each linked to the next.

        Clause 0 has no review, clause 1 has one, and every later clause has two.
        """
        document = Document.objects.create(title="Lease", creator=self.owner)
        document, *_ = self.corpus.add_document(document=document, user=self.owner)
        rows = [
            Annotation.objects.create(
                document=document,
                corpus=self.corpus,
                annotation_label=self.label,
                raw_text=f"clause {number}",
                creator=self.owner,
                json={},
                **source,
            )
            for number in range(clauses)
        ]
        for number, row in enumerate(rows):
            for reviewer in (self.owner, self.reader)[: min(number, 2)]:
                UserFeedback.objects.create(
                    commented_annotation=row,
                    creator=reviewer,
                    approved=reviewer == self.owner,
                    comment=f"{reviewer.username} on {number}",
                )
        for start, end in zip(rows, rows[1:]):
            link = Relationship.objects.create(
                document=document,
                corpus=self.corpus,
                relationship_label=self.label,
                creator=self.owner,
            )
            link.source_annotations.add(start)
            link.target_annotations.add(end)
        return document

    def open(self, document, user, text=None):
        data, queries = self.execute(
            DOCUMENT,
            user,
            id=to_global_id("DocumentType", document.pk),
            corpus=to_global_id("CorpusType", self.corpus.pk),
            text=text,
        )
        return data["document"], queries

    def assert_reviews(self, annotations):
        """Everyone who reads a clause sees all its reviews, the latest last."""
        latest = {
            row["rawText"]: (
                row["feedbackCount"],
                row["userFeedback"]["totalCount"],
                [edge["node"] for edge in row["userFeedback"]["edges"]],
            )
            for row in annotations
        }
        self.assertEqual(
            latest,
            {
                "clause 0": (0, 0, []),
                "clause 1": (1, 1, [{"approved": True, "comment": "owner on 1"}]),
                "clause 2": (2, 2, [{"approved": False, "comment": "reader on 2"}]),
            },
        )

    def test_each_annotation_keeps_its_own_reviews(self):
        document = self.document(3)
        for user in (self.owner, self.reader):
            with self.subTest(user=user.username):
                self.assert_reviews(self.open(document, user)[0]["allAnnotations"])

    def test_a_review_that_the_viewer_may_not_read_is_neither_listed_nor_counted(self):
        """Parser output is shared by all copies of a file, its reviews are not."""
        document = self.document(0)
        document.structural_annotation_set = StructuralAnnotationSet.objects.create(
            content_hash="shared", creator=self.owner
        )
        document.save()
        heading = Annotation.objects.create(
            structural_set=document.structural_annotation_set,
            structural=True,
            annotation_label=self.label,
            raw_text="heading",
            creator=self.owner,
            json={},
        )
        for is_public in (False, True):
            UserFeedback.objects.create(
                commented_annotation=heading,
                creator=self.owner,
                approved=True,
                comment="public" if is_public else "private",
                is_public=is_public,
            )

        for user, expected in ((self.owner, 2), (self.reader, 1)):
            with self.subTest(user=user.username):
                (row,) = self.open(document, user)[0]["allAnnotations"]
                self.assertEqual(row["rawText"], "heading")
                self.assertEqual(row["feedbackCount"], expected)
                self.assertEqual(row["userFeedback"]["totalCount"], expected)
                self.assertEqual(
                    [edge["node"]["comment"] for edge in row["userFeedback"]["edges"]],
                    ["public"],
                )

    def test_a_list_counts_the_reviews_of_all_its_annotations_together(self):
        self.document(3)
        for user in (self.owner, self.reader):
            with self.subTest(user=user.username):
                _, short = self.execute(ANNOTATIONS, user, first=2)
                data, long = self.execute(ANNOTATIONS, user, first=3)
                nodes = [edge["node"] for edge in data["annotations"]["edges"]]
                self.assertEqual(
                    {node["rawText"]: node["feedbackCount"] for node in nodes},
                    {"clause 0": 0, "clause 1": 1, "clause 2": 2},
                )
                self.assertEqual(long, short)

    def test_each_relationship_keeps_its_own_ends(self):
        document = self.document(3)

        links = self.open(document, self.reader)[0]["allRelationships"]
        filtered = self.open(document, self.reader, text="2")[0]["allRelationships"]

        self.assertCountEqual(
            [
                (texts(link["sourceAnnotations"]), texts(link["targetAnnotations"]))
                for link in links
            ],
            [(["clause 0"], ["clause 1"]), (["clause 1"], ["clause 2"])],
        )
        self.assertEqual(
            {link["sourceAnnotations"]["totalCount"] for link in links}, {1}
        )
        # A filter still applies to rows that were loaded beforehand.
        self.assertCountEqual(
            [texts(link["targetAnnotations"]) for link in filtered], [[], ["clause 2"]]
        )

    def test_a_longer_document_takes_no_more_queries(self):
        for user in (self.owner, self.reader):
            with self.subTest(user=user.username):
                _, short = self.open(self.document(3), user)
                view, long = self.open(self.document(9), user)
                self.assertEqual(len(view["allAnnotations"]), 9)
                self.assertEqual(len(view["allRelationships"]), 8)
                self.assertEqual(long, short)

    def test_annotations_of_an_analysis_load_their_reviews_together(self):
        engine = GremlinEngine.objects.create(url="http://test", creator=self.owner)
        analyzer = Analyzer.objects.create(
            id="reviewer", host_gremlin=engine, creator=self.owner
        )
        counts = []
        for clauses in (3, 9):
            analysis = Analysis.objects.create(
                analyzer=analyzer, analyzed_corpus=self.corpus, creator=self.owner
            )
            document = self.document(clauses, analysis=analysis)
            analysis.analyzed_documents.add(document)
            data, queries = self.execute(
                ANALYSIS, self.owner, id=to_global_id("AnalysisType", analysis.pk)
            )
            annotations = data["analysis"]["fullAnnotationList"]
            self.assertEqual(len(annotations), clauses)
            if clauses == 3:
                self.assert_reviews(annotations)
            counts.append(queries)
        self.assertEqual(counts[0], counts[1])

"""A citation is shown to people who can read everything it touches."""

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from walls import barriers

from opencontractserver.annotations.models import (
    TOKEN_LABEL,
    Annotation,
    AnnotationLabel,
    CorpusReference,
    StructuralAnnotationSet,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.enrichment.constants import LABEL_REF_DOC, REF_DOCUMENT
from opencontractserver.enrichment.services import CorpusReferenceService
from opencontractserver.tests.helpers import execute_as
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user


class CitationTests(TestCase):
    owner: User
    reader: User
    label: AnnotationLabel

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username="owner")
        cls.reader = User.objects.create_user(username="reader")
        cls.label = AnnotationLabel.objects.create(
            text=LABEL_REF_DOC, label_type=TOKEN_LABEL, creator=cls.owner
        )

    def corpus(self, title):
        return Corpus.objects.create(title=title, creator=self.owner)

    def document(self, title, corpus=None, **fields):
        document = Document.objects.create(title=title, creator=self.owner, **fields)
        if corpus:
            DocumentPath.objects.create(
                document=document,
                corpus=corpus,
                path=f"/{title}",
                version_number=1,
                creator=self.owner,
            )
        return document

    def annotation(self, **where):
        return Annotation.objects.create(
            raw_text="Section 2",
            page=1,
            annotation_label=self.label,
            creator=self.owner,
            **where,
        )

    def cite(self, corpus, source, **target):
        return CorpusReference.objects.create(
            corpus=corpus,
            source_annotation=source,
            reference_type=REF_DOCUMENT,
            creator=self.owner,
            **target,
        )

    def share(self, *rows, rights=(P.READ,)):
        for row in rows:
            set_permissions_for_obj_to_user(self.reader, row, list(rights))

    def shown(self, method, *args, **options):
        rows = getattr(CorpusReferenceService, method)(self.reader, *args, **options)
        return set(rows.values_list("pk", flat=True))

    def test_every_end_has_to_be_readable(self):
        corpus = self.corpus("Citing")
        source = {
            "corpus": corpus,
            "corpus of the source": self.corpus("Of the source"),
            "document of the source": self.document("Source", corpus),
        }
        target = {
            "target document": self.document("Target"),
            "target corpus": self.corpus("Target"),
            "document of the target": self.document("Of the target"),
            "corpus of the target": self.corpus("Of the target"),
        }
        citation = self.cite(
            corpus,
            self.annotation(
                corpus=source["corpus of the source"],
                document=source["document of the source"],
            ),
            target_document=target["target document"],
            target_corpus=target["target corpus"],
            target_annotation=self.annotation(
                corpus=target["corpus of the target"],
                document=target["document of the target"],
            ),
        )
        ends = source | target
        self.share(*ends.values())
        self.assertEqual(self.shown("for_user"), {citation.pk})
        self.assertTrue(citation.user_can(self.reader, P.READ))
        for name, row in ends.items():
            with self.subTest(hidden=name):
                self.share(row, rights=())
                self.assertEqual(self.shown("for_user"), set())
                self.assertFalse(citation.user_can(self.reader, P.READ))
                self.assertEqual(
                    self.shown("visible_to_user_by_source"),
                    set() if name in source else {citation.pk},
                )
                self.share(row)

    def test_a_shared_structure_takes_one_readable_document(self):
        corpus = self.corpus("Citing")
        structure = StructuralAnnotationSet.objects.create(content_hash="a" * 64)
        elsewhere = StructuralAnnotationSet.objects.create(content_hash="b" * 64)
        documents = [
            self.document(title, corpus, structural_annotation_set=structure)
            for title in ("First", "Second")
        ]
        unrelated = self.document("Third", corpus, structural_annotation_set=elsewhere)
        citation = self.cite(
            corpus, self.annotation(structural_set=structure, structural=True)
        )
        self.share(corpus, unrelated)
        self.assertEqual(self.shown("for_user"), set())
        for document in documents:
            self.share(document)
            self.assertEqual(self.shown("for_user"), {citation.pk})
            self.share(document, rights=())

    def test_a_shared_structure_counts_where_a_document_with_it_is_current(self):
        corpus, other = self.corpus("Citing"), self.corpus("Other")
        structure = StructuralAnnotationSet.objects.create(content_hash="a" * 64)
        document = self.document("First", other, structural_annotation_set=structure)
        citation = self.cite(
            corpus, self.annotation(structural_set=structure, structural=True)
        )
        self.share(corpus, other, document)
        self.assertEqual(self.shown("for_user"), set())
        self.assertEqual(self.shown("for_user", include_historical=True), {citation.pk})

    def test_a_wall_hides_the_citations_that_touch_it(self):
        corpus, walled = self.corpus("Citing"), self.corpus("Matter")
        source = self.document("Memo", corpus)
        secret = self.document("Complaint", walled)
        about = self.cite(
            corpus,
            self.annotation(corpus=corpus, document=source),
            target_document=secret,
            target_corpus=walled,
        )
        by = self.cite(
            walled,
            self.annotation(corpus=walled, document=secret),
            target_document=source,
        )
        self.share(corpus, walled, source, secret)
        self.assertEqual(self.shown("for_user"), {about.pk, by.pk})
        barriers.screen("Conflict", parties=[self.reader], objects=[walled])
        with override_settings(WALLS_ENFORCE_WALLS=True):
            self.assertEqual(self.shown("for_user"), set())
            self.assertEqual(self.shown("visible_to_user_by_source"), {about.pk})

    def test_the_citations_of_a_document(self):
        corpus, other = self.corpus("Citing"), self.corpus("Other")
        document = self.document("Agreement", corpus)
        neighbour = self.document("Annex", corpus)
        outsider = self.document("Outsider", other)
        self.share(corpus, other, document, neighbour, outsider)
        here = {"corpus": corpus, "document": neighbour}
        outbound = self.cite(corpus, self.annotation(corpus=corpus, document=document))
        inbound = self.cite(corpus, self.annotation(**here), target_document=document)
        from_outside = self.cite(
            other,
            self.annotation(corpus=other, document=outsider),
            target_document=document,
            target_corpus=corpus,
        )
        # Neither by the document nor about it, or not in this corpus.
        self.cite(corpus, self.annotation(**here), target_document=neighbour)
        self.cite(
            other,
            self.annotation(corpus=other, document=outsider),
            target_document=document,
        )
        self.assertEqual(
            self.shown("for_document", document, corpus.pk),
            {outbound.pk, inbound.pk, from_outside.pk},
        )
        self.share(outsider, rights=())
        self.assertEqual(
            self.shown("for_document", document, corpus.pk), {outbound.pk, inbound.pk}
        )

    def test_the_citations_of_a_document_follow_its_versions(self):
        corpus, other = self.corpus("Citing"), self.corpus("Other")
        first = self.document("First", is_current=False)
        second = self.document(
            "Second", corpus, version_tree_id=first.version_tree_id, parent=first
        )
        neighbour = self.document("Annex", corpus)
        self.share(corpus, other, first, second, neighbour)
        of_the_first = self.cite(
            corpus,
            self.annotation(corpus=corpus, document=neighbour),
            target_document=first,
        )
        # In another corpus.
        self.cite(other, self.annotation(corpus=other, document=second))
        self.assertEqual(
            self.shown("for_document", second, corpus.pk, include_historical=True),
            {of_the_first.pk},
        )
        # ``first`` has no current path, so what it cites is history.
        by_the_first = self.cite(corpus, self.annotation(corpus=corpus, document=first))
        self.assertEqual(
            self.shown("for_document", first, corpus.pk), {of_the_first.pk}
        )
        self.assertEqual(
            self.shown("for_document", first, corpus.pk, include_historical=True),
            {of_the_first.pk, by_the_first.pk},
        )

    def test_graphql_applies_the_rule_wherever_a_citation_is_reached(self):
        corpus = self.corpus("Citing")
        source, target = self.document("Source", corpus), self.document("Target")
        annotation = self.annotation(corpus=corpus, document=source)
        citation = self.cite(corpus, annotation, target_document=target)
        self.share(corpus, source)
        node = {"node": {"id": to_global_id("CorpusReferenceType", citation.pk)}}

        def reached():
            return execute_as(
                self.reader,
                """query ($corpus: ID!, $annotation: ID!) {
                  corpus(id: $corpus) { references { edges { node { id } } } }
                  annotation(id: $annotation) {
                    outboundReferences { edges { node { id } } }
                  }
                  corpusReferences(corpusId: $corpus) { edges { node { id } } }
                }""",
                corpus=to_global_id("CorpusType", corpus.pk),
                annotation=to_global_id("AnnotationType", annotation.pk),
            )

        for edges in ([], [node]):
            answer = reached()
            for shown in (
                answer["corpus"]["references"],
                answer["annotation"]["outboundReferences"],
                answer["corpusReferences"],
            ):
                self.assertEqual(shown["edges"], edges)
            self.share(target)

    def test_graphql_names_the_version_that_was_cited(self):
        corpus = self.corpus("Citing")
        source = self.document("Source", corpus)
        self.share(corpus, source)
        for version in (1, 3):
            target = self.document(f"Version {version}", corpus)
            DocumentPath.objects.filter(document=target).update(version_number=version)
            self.share(target)
            self.cite(
                corpus,
                self.annotation(corpus=corpus, document=source),
                target_document=target,
            )
        answer = execute_as(
            self.reader,
            """query ($corpus: ID!) {
              corpusReferences(corpusId: $corpus) {
                edges { node { targetVersionNumber targetDocument { title } } }
              }
            }""",
            corpus=to_global_id("CorpusType", corpus.pk),
        )
        nodes = [edge["node"] for edge in answer["corpusReferences"]["edges"]]
        self.assertEqual(
            {
                node["targetDocument"]["title"]: node["targetVersionNumber"]
                for node in nodes
            },
            {"Version 1": 1, "Version 3": 3},
        )

    def test_the_query_does_not_grow_with_the_library(self):
        def sent():
            with CaptureQueriesContext(connection) as queries:
                self.shown("for_corpus", corpus.pk)
                self.shown("for_document", document, corpus.pk)
                self.shown("visible_to_user_by_source")
            self.assertEqual(len(queries), 3)
            return [len(query["sql"]) for query in queries.captured_queries]

        corpus = self.corpus("Citing")
        document = self.document("Agreement", corpus)
        self.share(corpus, document)
        before = sent()
        self.share(*(self.document(f"Document {n}") for n in range(30)))
        self.assertEqual(sent(), before)

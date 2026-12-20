"""Exercise the nested GraphQL surface with corpus READ and no document grant."""

from types import SimpleNamespace

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from config.graphql.schema import schema
from opencontractserver.annotations.models import (
    DOC_TYPE_LABEL,
    Annotation,
    AnnotationLabel,
    Relationship,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import (
    Document,
    DocumentPath,
)
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user


class NestedDocumentVisibilityTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="nested-owner")
        self.reader = User.objects.create_user(username="nested-reader")
        self.corpus = Corpus.objects.create(title="Shared", creator=self.owner)
        self.doc = self.add_document("current")
        self.other = self.add_document("other")
        self.c = to_global_id("CorpusType", self.corpus.pk)
        self.d = to_global_id("DocumentType", self.doc.pk)
        self.grant(self.corpus)
        self.label = AnnotationLabel.objects.create(
            creator=self.owner, text="Public badge", label_type=DOC_TYPE_LABEL
        )

    def add_document(self, title):
        doc = Document.objects.create(creator=self.owner, title=title)
        DocumentPath.objects.create(
            document=doc,
            corpus=self.corpus,
            creator=self.owner,
            path=f"/{title}",
            version_number=1,
        )
        return doc

    def grant(self, obj, *actions):
        set_permissions_for_obj_to_user(self.reader, obj, [P.READ, *actions])

    def query(self, query, **variables):
        result = schema.execute_sync(
            query,
            variable_values=variables,
            context_value=SimpleNamespace(user=self.reader),
        )
        self.assertIsNone(result.errors)
        return result.data

    def document(self, fields):
        return self.query(
            "query($d: ID!, $c: ID!) { document(id:$d, corpusId:$c) { "
            + fields
            + " } }",
            d=self.d,
            c=self.c,
        )["document"]

    def test_relationship_batch_rejects_cross_document_endpoints_and_moves(self):
        self.grant(self.doc, P.UPDATE)
        self.grant(self.other, P.UPDATE)
        self.grant(self.corpus, P.UPDATE)
        relationship = Relationship.objects.create(
            creator=self.owner,
            document=self.doc,
            corpus=self.corpus,
            relationship_label=self.label,
        )
        first, second = (
            Annotation.objects.create(
                creator=self.owner,
                document=doc,
                corpus=self.corpus,
                annotation_label=self.label,
            )
            for doc in (self.doc, self.other)
        )
        valid = {
            "id": to_global_id("RelationshipType", relationship.pk),
            "documentId": self.d,
            "corpusId": self.c,
            "relationshipLabelId": to_global_id("AnnotationLabelType", self.label.pk),
            "sourceIds": [to_global_id("AnnotationType", first.pk)],
            "targetIds": [],
        }
        mutation = """mutation($rows:[RelationInputType]) {
            updateRelationships(relationships:$rows) { ok }
        }"""
        for change in (
            {"documentId": to_global_id("DocumentType", self.other.pk)},
            {"targetIds": [to_global_id("AnnotationType", second.pk)]},
        ):
            result = self.query(mutation, rows=[valid, {**valid, **change}])
            self.assertFalse(result["updateRelationships"]["ok"])
            self.assertFalse(relationship.source_annotations.exists())
        self.assertTrue(self.query(mutation, rows=[valid])["updateRelationships"]["ok"])
        self.assertTrue(relationship.source_annotations.filter(pk=first.pk).exists())

    def test_path_events_require_independent_access_to_each_version(self):
        previous = Document.objects.create(
            creator=self.owner,
            title="Previous",
            version_tree_id=self.doc.version_tree_id,
            is_current=False,
        )
        old = DocumentPath.objects.create(
            creator=self.owner,
            corpus=self.corpus,
            document=previous,
            path="/old",
            version_number=1,
            is_current=False,
        )
        DocumentPath.objects.filter(document=self.doc).update(
            parent=old, version_number=2
        )
        Document.objects.filter(pk=self.doc.pk).update(parent=previous)
        fields = "hasVersionHistory pathHistory(corpusId:$c) { events { path } originalPath moveCount }"
        self.assertEqual(self.document(fields)["pathHistory"]["events"], [])
        self.grant(self.doc)
        history = self.document(fields)["pathHistory"]
        self.assertEqual(history["events"], [{"path": "/current"}])
        self.assertEqual(history["originalPath"], "/current")
        self.assertEqual(history["moveCount"], 0)
        self.assertFalse(self.document(fields)["hasVersionHistory"])
        self.grant(previous)
        self.assertTrue(self.document(fields)["hasVersionHistory"])
        self.assertEqual(len(self.document(fields)["pathHistory"]["events"]), 2)

    def test_creation_is_projected_once_per_page_and_corpus(self):
        self.grant(self.corpus, P.CREATE)
        self.grant(self.doc)
        private = Corpus.objects.create(title="Private", creator=self.reader)

        def page(size):
            with CaptureQueriesContext(connection) as queries:
                result = self.query(
                    """
                    query($scope:String!, $c:ID!, $other:ID!, $first:Int!) {
                        documents(inCorpusWithId:$scope, first:$first) {
                            edges { node { id ...Capabilities } }
                        }
                    }
                    fragment Capabilities on DocumentType {
                        hasVersionHistory
                        can: canCreateAnnotations(corpusId:$c)
                        unrelated: canCreateAnnotations(corpusId:$other)
                    }
                """,
                    scope=self.c,
                    c=self.c,
                    other=to_global_id("CorpusType", private.pk),
                    first=size,
                )
            return [edge["node"] for edge in result["documents"]["edges"]], len(queries)

        page(1)
        _, small = page(1)
        docs, large = page(2)
        self.assertEqual(len(docs), 2)
        self.assertEqual(large, small)
        for doc in docs:
            self.assertEqual(doc["can"], doc["id"] == self.d)
            self.assertFalse(doc["unrelated"])

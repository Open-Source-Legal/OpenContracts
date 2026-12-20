"""``sourceAnnotationIds`` / ``targetAnnotationIds`` list every readable endpoint.

The ``sourceAnnotations`` / ``targetAnnotations`` connections are capped at
``RELAY_CONNECTION_MAX_LIMIT`` per page, so clients had to page each
relationship (issue #2609). The ID lists return the same rows in one field.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase

from config.graphql.schema import schema
from config.graphql.testing import Client
from opencontractserver.annotations.models import (
    RELATIONSHIP_LABEL,
    SPAN_LABEL,
    Annotation,
    AnnotationLabel,
    Relationship,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.utils.ids import to_global_id

QUERY = """
query Endpoints($id: ID!) {
  relationship(id: $id) {
    sourceAnnotationIds
    targetAnnotationIds
    targetAnnotations(first: 100) { pageInfo { hasNextPage } }
  }
}
"""


class RelationshipEndpointIdsTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.user = users.create_user(username="endpoints")
        stranger = users.create_user(username="stranger")
        corpus = Corpus.objects.create(title="Endpoints", creator=self.user)
        document, _, _ = corpus.add_document(
            document=Document.objects.create(title="Readable", creator=self.user),
            user=self.user,
        )
        private = Document.objects.create(title="Private", creator=stranger)
        label = AnnotationLabel.objects.create(
            text="Clause", creator=self.user, label_type=SPAN_LABEL
        )

        def annotations(count, document, corpus, creator):
            return Annotation.objects.bulk_create(
                Annotation(
                    document=document,
                    corpus=corpus,
                    raw_text="clause",
                    annotation_label=label,
                    annotation_type=SPAN_LABEL,
                    creator=creator,
                )
                for _ in range(count)
            )

        # One more than a connection page holds.
        self.readable = annotations(101, document, corpus, self.user)
        [hidden] = annotations(1, private, None, stranger)
        self.relationship = Relationship.objects.create(
            relationship_label=AnnotationLabel.objects.create(
                text="Defines", creator=self.user, label_type=RELATIONSHIP_LABEL
            ),
            document=document,
            corpus=corpus,
            creator=self.user,
        )
        self.relationship.source_annotations.set(self.readable[:1])
        self.relationship.target_annotations.set([*self.readable, hidden])

    def test_ids_list_every_readable_endpoint_in_one_field(self):
        result = Client(schema).execute(
            QUERY,
            variables={"id": to_global_id("RelationshipType", self.relationship.pk)},
            context_value=type("Request", (), {"user": self.user})(),
        )

        self.assertIsNone(result.get("errors"), result.get("errors"))
        node = result["data"]["relationship"]
        self.assertTrue(node["targetAnnotations"]["pageInfo"]["hasNextPage"])
        ids = [to_global_id("AnnotationType", a.pk) for a in self.readable]
        self.assertEqual(node["targetAnnotationIds"], ids)
        self.assertEqual(node["sourceAnnotationIds"], ids[:1])

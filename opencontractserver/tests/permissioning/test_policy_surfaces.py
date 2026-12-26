"""What GraphQL shows of models whose rule used to live in the resolvers."""

from types import SimpleNamespace

from django.core.exceptions import ObjectDoesNotExist
from django.test import TestCase, override_settings
from graphql import GraphQLError
from walls import barriers

import config.graphql.schema  # noqa: F401  (registers the types)
from config.graphql.core.relay import get_node_from_global_id
from opencontractserver.annotations.models import AuthorityNamespace
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentSummaryRevision
from opencontractserver.notifications.models import Notification
from opencontractserver.tests.helpers import execute_as
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

HISTORY = """
    query ($document: ID, $corpus: ID!) {
        document(id: $document) {
            summaryContent(corpusId: $corpus)
            summaryRevisions(corpusId: $corpus) { version snapshot }
        }
    }
"""


class PolicySurfaceTests(TestCase):
    owner: User
    colleague: User
    corpus: Corpus
    document: Document

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user("surface-owner")
        cls.colleague = User.objects.create_user("surface-colleague")
        cls.corpus = Corpus.objects.create(title="Deals", creator=cls.owner)
        cls.document, _, _ = cls.corpus.add_document(
            document=Document.objects.create(title="Lease", creator=cls.owner),
            user=cls.owner,
        )
        for text in ("First", "Second"):
            cls.document.update_summary(
                new_content=text, author=cls.owner, corpus=cls.corpus
            )

    def history(self, user):
        shown = execute_as(
            user,
            HISTORY,
            document=to_global_id("DocumentType", self.document.pk),
            corpus=to_global_id("CorpusType", self.corpus.pk),
        )["document"]
        return shown and [row["version"] for row in shown["summaryRevisions"]]

    def test_the_history_of_a_summary_is_read_like_the_summary(self):
        self.assertEqual(self.history(self.owner), [1, 2])
        self.assertIsNone(self.history(self.colleague))
        # The document alone does not open what was written about it in the corpus.
        set_permissions_for_obj_to_user(self.colleague, self.document, [P.READ])
        self.assertEqual(self.history(self.colleague), [])
        set_permissions_for_obj_to_user(self.colleague, self.corpus, [P.READ])
        self.assertEqual(self.history(self.colleague), [1, 2])

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_reading_the_corpus_is_enough_unless_the_document_is_walled_off(self):
        rows = DocumentSummaryRevision.objects
        set_permissions_for_obj_to_user(self.colleague, self.corpus, [P.READ])
        self.assertEqual(rows.visible_to_user(self.colleague).count(), 2)
        barriers.screen("Memo", objects=[self.document], parties=[self.colleague])
        self.assertFalse(rows.visible_to_user(self.colleague).exists())

    def opens(self, user, row, type_name):
        info = SimpleNamespace(context=SimpleNamespace(user=user))
        try:
            found = get_node_from_global_id(info, to_global_id(type_name, row.pk))
        except (GraphQLError, ObjectDoesNotExist):
            return False
        return found == row

    def test_a_lookup_by_id_follows_the_same_rule(self):
        admin = User.objects.create_superuser("surface-admin", password="x")
        notice = Notification.objects.create(
            recipient=self.owner, notification_type="REPLY"
        )
        statute = AuthorityNamespace.objects.create(prefix="surface")
        for row, type_name, readers in (
            (notice, "NotificationType", {self.owner}),
            (statute, "AuthorityNamespaceNode", {admin}),
            (
                self.document.summary_revisions.first(),
                "DocumentSummaryRevisionType",
                {self.owner},
            ),
        ):
            for user in (self.owner, self.colleague, admin):
                with self.subTest(type_name, user=user.username):
                    self.assertEqual(self.opens(user, row, type_name), user in readers)

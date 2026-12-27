"""Parser output has the rights of its document, and of a corpus that has the document.

It is on the set that all copies of a document share. Rows from before there were sets
are on the document itself. Neither names a corpus, and every surface has to agree that
both belong to one all the same.
"""

from typing import Any, ClassVar

from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from walls import barriers

from opencontractserver.annotations.models import (
    TOKEN_LABEL,
    Annotation,
    AnnotationLabel,
    Relationship,
    StructuralAnnotationSet,
)
from opencontractserver.annotations.services import (
    AnnotationService,
    RelationshipService,
)
from opencontractserver.corpuses.services import CorpusDocumentService
from opencontractserver.documents.models import Document
from opencontractserver.feedback.models import UserFeedback
from opencontractserver.shared.services.authorization.annotations import (
    attached_corpus_annotations,
)
from opencontractserver.shared.services.base import BaseService
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.permissioning.test_private_names import NamesTestCase
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)

LISTS: dict[type, tuple[Any, Any]] = {
    Annotation: (
        AnnotationService.get_corpus_annotations,
        AnnotationService.get_document_annotations,
    ),
    Relationship: (
        RelationshipService.get_corpus_relationships,
        RelationshipService.get_document_relationships,
    ),
}
IN_CORPUS = {"search in the corpus", "corpus list", "document list in the corpus"}
BY_ITSELF = {"browse", "single check"}


class ParserOutputTests(NamesTestCase):
    """``counsel`` owns the lease, ``colleague`` reads the corpus that has it."""

    counsel: ClassVar[User]
    outsider: ClassVar[User]
    lease: ClassVar[Document]
    rows: ClassVar[dict[str, Any]]

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.counsel = User.objects.create_user("counsel", slug="counsel")
        cls.outsider = User.objects.create_user("outsider", slug="outsider")
        grant(cls.colleague, cls.corpus, [P.READ])
        cls.lease = cls.file(
            cls.corpus,
            "Lease of counsel",
            cls.counsel,
            structural_annotation_set=StructuralAnnotationSet.objects.create(
                content_hash="lease"
            ),
        )
        grant(cls.counsel, cls.lease, [P.CRUD])
        shapes: dict[str, dict[str, Any]] = {
            "on the document": {"document": cls.lease},
            "on the set": {"structural_set": cls.lease.structural_annotation_set},
        }
        cls.rows = {
            f"{model.__name__} {shape}": model.objects.create(
                structural=True, creator=cls.counsel, **parent
            )
            for shape, parent in shapes.items()
            for model in (Annotation, Relationship)
        }

    def surfaces_showing(self, user, row) -> set[str]:
        model, corpus = type(row), self.corpus.pk
        in_corpus, on_document = LISTS[model]
        listings = {
            "search in the corpus": BaseService.filter_retrievable(
                model, user, corpus_id=corpus
            ),
            "corpus list": in_corpus(corpus, user),
            "document list in the corpus": on_document(
                self.lease.pk, user, corpus_id=corpus
            ),
            "browse": model.objects.visible_to_user(user),
        }
        shown = {name for name, rows in listings.items() if rows.filter(pk=row.pk)}
        if type(row).objects.get(pk=row.pk).user_can(user, P.READ):
            shown.add("single check")
        return shown

    def assert_shown(self, user, expected):
        for name, row in self.rows.items():
            with self.subTest(user=user.username, row=name):
                self.assertEqual(self.surfaces_showing(user, row), expected)

    def test_the_corpus_shows_it_to_its_readers(self):
        self.assert_shown(self.owner, IN_CORPUS | BY_ITSELF)
        self.assert_shown(self.colleague, IN_CORPUS | BY_ITSELF)

    def test_the_document_shows_it_to_its_own_readers(self):
        self.assert_shown(self.counsel, BY_ITSELF)

    def test_nobody_else_sees_it(self):
        self.assert_shown(self.outsider, set())
        self.assert_shown(AnonymousUser(), set())

    def test_a_public_corpus_shows_it_to_visitors(self):
        self.corpus.is_public = True
        self.corpus.save()
        self.assert_shown(AnonymousUser(), IN_CORPUS | BY_ITSELF)

    def test_it_goes_to_the_trash_with_the_document(self):
        CorpusDocumentService.remove_document_from_corpus(
            user=self.owner, document=self.lease, corpus=self.corpus
        )
        self.assert_shown(self.colleague, set())

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_wall_around_the_document_closes_it(self):
        barriers.screen("Conflict", parties=[self.colleague], objects=[self.lease])
        self.assert_shown(self.colleague, set())
        self.assert_shown(self.owner, IN_CORPUS | BY_ITSELF)

    def test_a_review_stays_with_the_copy_it_was_written_on(self):
        """All copies of a file share the set, and the corpus has only one of them."""
        for shape, readers in {
            "on the set": [self.counsel],
            "on the document": [self.counsel, self.colleague],
        }.items():
            review = UserFeedback.objects.create(
                commented_annotation=self.rows[f"Annotation {shape}"],
                creator=self.counsel,
                comment="Weak on the renewal terms",
            )
            for user in (self.counsel, self.colleague, self.outsider):
                with self.subTest(user=user.username, row=shape):
                    reads = user in readers
                    listed = UserFeedback.objects.visible_to_user(user)
                    self.assertEqual(listed.filter(pk=review.pk).exists(), reads)
                    self.assertEqual(review.user_can(user, P.READ), reads)

    def test_a_review_on_the_set_takes_read_on_every_copy(self):
        """It does not say on which copy it was written, and the upload is one too."""
        heading = self.rows["Annotation on the set"]
        partner = User.objects.create_user("partner")
        grant(partner, self.lease, [P.READ])
        review = UserFeedback.objects.create(
            commented_annotation=heading,
            creator=User.objects.create_superuser("reviewer"),
            comment="Weak on the renewal terms",
        )

        def assert_read_by(*readers):
            for user in (self.counsel, partner, self.colleague, self.outsider):
                with self.subTest(user=user.username, readers=len(readers)):
                    reads = user in readers
                    listed = UserFeedback.objects.visible_to_user(user)
                    self.assertEqual(listed.filter(pk=review.pk).exists(), reads)
                    self.assertEqual(review.user_can(user, P.READ), reads)

        assert_read_by(self.counsel)
        upload = self.lease.source_document
        assert upload is not None
        grant(partner, upload, [P.READ])
        assert_read_by(self.counsel, partner)
        copy = Document.objects.create(
            title="Copy of the outsider",
            creator=self.outsider,
            structural_annotation_set=self.lease.structural_annotation_set,
        )
        # Each of them still reads the heading, in the copy that they have.
        assert_read_by()
        for user in (self.counsel, partner, self.outsider):
            self.assertTrue(heading.user_can(user, P.READ))
        grant(partner, copy, [P.READ])
        assert_read_by(partner)
        grant(self.outsider, review, [P.READ])
        assert_read_by(partner, self.outsider)

    def test_the_api_counts_only_the_reviews_that_it_shows(self):
        for shape in ("on the set", "on the document"):
            UserFeedback.objects.create(
                commented_annotation=self.rows[f"Annotation {shape}"],
                creator=self.counsel,
                comment=shape,
            )
        data = execute_as(
            self.colleague,
            """query ($corpus: ID!) {
                corpusStats(corpusId: $corpus) { totalComments }
                annotations(corpusId: $corpus, structural: true) { edges { node {
                    feedbackCount
                    userFeedback { edges { node { comment } } }
                } } }
            }""",
            corpus=to_global_id("CorpusType", self.corpus.pk),
        )
        rows = [edge["node"] for edge in data["annotations"]["edges"]]
        shown = [
            [edge["node"]["comment"] for edge in row["userFeedback"]["edges"]]
            for row in rows
        ]
        self.assertCountEqual(shown, [[], ["on the document"]])
        self.assertEqual([row["feedbackCount"] for row in rows], [*map(len, shown)])
        self.assertEqual(data["corpusStats"]["totalComments"], 1)

    def test_reading_is_all_that_a_corpus_gives(self):
        grant(self.colleague, self.corpus, [P.CRUD])
        for name, row in self.rows.items():
            for action in (P.UPDATE, P.DELETE):
                with self.subTest(row=name, action=action):
                    self.assertFalse(row.user_can(self.colleague, action))

    def test_an_own_note_outside_a_corpus_stays_with_the_document(self):
        """Only the parser's rows belong to every corpus that has the document."""
        note = Annotation.objects.create(document=self.lease, creator=self.counsel)
        self.assertEqual(self.surfaces_showing(self.colleague, note), set())
        self.assertEqual(self.surfaces_showing(self.counsel, note), BY_ITSELF)

    def test_labels_of_the_document_reach_the_reader_of_the_corpus(self):
        heading = self.rows["Annotation on the document"]
        heading.annotation_label = AnnotationLabel.objects.create(
            text="Heading", label_type=TOKEN_LABEL, creator=self.counsel
        )
        heading.save()
        shown = attached_corpus_annotations(self.colleague, self.corpus.pk)
        self.assertIn(heading, shown)
        counted = AnnotationService.get_label_distribution_for_corpus(
            self.corpus,
            CorpusDocumentService.get_corpus_documents(
                self.colleague, self.corpus
            ).values("pk"),
            top_n=5,
            user=self.colleague,
        )
        self.assertEqual(
            [row["annotation_label__text"] for row in counted], ["Heading"]
        )

    def test_the_api_gives_the_reader_the_same_rows_and_rights(self):
        query = """
            query ($corpus: ID!) {
                scoped: annotations(corpusId: $corpus, structural: true) {
                    edges { node { id myPermissions document { title } corpus { id } } }
                }
                all: annotations(structural: true) {
                    edges { node { id myPermissions document { title } corpus { id } } }
                }
            }
        """
        ids = {
            to_global_id("AnnotationType", row.pk)
            for row in self.rows.values()
            if isinstance(row, Annotation)
        }
        corpus = to_global_id("CorpusType", self.corpus.pk)
        for user, scoped, everywhere in (
            (self.colleague, ids, ids),
            (self.counsel, set(), ids),
            (self.outsider, set(), set()),
        ):
            data = execute_as(user, query, corpus=corpus)
            for name, expected in (("scoped", scoped), ("all", everywhere)):
                with self.subTest(user=user.username, listing=name):
                    nodes = [edge["node"] for edge in data[name]["edges"]]
                    self.assertEqual({node["id"] for node in nodes}, expected)
                    # A card opens the document, through the corpus if it can be read.
                    through = corpus if user == self.colleague else None
                    for node in nodes:
                        self.assertEqual(
                            node["document"], {"title": "Lease of counsel"}
                        )
                        self.assertEqual((node["corpus"] or {}).get("id"), through)
                        rights = {name.split("_")[0] for name in node["myPermissions"]}
                        self.assertIn("read", rights)
                        self.assertTrue(rights.isdisjoint({"update", "remove"}))

    def test_the_corpus_itself_lists_rows_with_their_document(self):
        data = execute_as(
            self.colleague,
            """query ($corpus: ID!) { corpus(id: $corpus) { annotations {
                edges { node { document { title } } }
            } } }""",
            corpus=to_global_id("CorpusType", self.corpus.pk),
        )
        titles = [
            (edge["node"]["document"] or {}).get("title")
            for edge in data["corpus"]["annotations"]["edges"]
        ]
        self.assertEqual(titles, ["Lease of counsel"] * 2)

    def test_a_search_outside_the_corpus_needs_the_document_itself(self):
        Annotation.objects.filter(structural=True).update(raw_text="Renewal terms")
        query = """query {
            discoverAnnotations(textSearch: "Renewal") { rawText }
            searchAnnotationsForMention(textSearch: "Renewal") {
                edges { node { rawText } }
            }
        }"""
        for user, expected in ((self.counsel, 2), (self.colleague, 0)):
            data = execute_as(user, query)
            for name, found in (
                ("discover", data["discoverAnnotations"]),
                ("mention", data["searchAnnotationsForMention"]["edges"]),
            ):
                with self.subTest(user=user.username, search=name):
                    self.assertEqual(len(found), expected)

    def test_cards_take_no_query_per_document(self):
        query = """
            query { annotations(structural: true) { edges { node {
                document { title creator { slug } } corpus { title creator { slug } }
            } } } }
        """

        def cost():
            cache.clear()  # The total of the unscoped list is kept for a while.
            with CaptureQueriesContext(connection) as queries:
                data = execute_as(self.colleague, query)
            for edge in data["annotations"]["edges"]:
                self.assertTrue(edge["node"]["document"])
                self.assertTrue(edge["node"]["corpus"])
            return len(data["annotations"]["edges"]), len(queries)

        few, before = cost()
        for number in range(6):
            on_set = StructuralAnnotationSet.objects.create(content_hash=f"{number}")
            document = self.file(
                self.corpus,
                f"Exhibit {number}",
                self.counsel,
                structural_annotation_set=on_set,
            )
            for parent in ({"document": document}, {"structural_set": on_set}):
                Annotation.objects.create(
                    structural=True, creator=self.counsel, **parent
                )
        many, after = cost()
        self.assertEqual(many, few + 12)
        self.assertEqual(after, before)

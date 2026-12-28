"""Rights are worked out for a whole page or batch, with the answers of one check."""

from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from walls import barriers

from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import Annotation, Note, Relationship
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import (
    Document,
    DocumentPath,
    DocumentRelationship,
)
from opencontractserver.extracts.models import Extract, Fieldset
from opencontractserver.shared.services.base import BaseService
from opencontractserver.tests.helpers import execute_as
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

ANNOTATIONS = """
  query ($corpus: ID!, $first: Int) {
    annotations(corpusId: $corpus, first: $first) {
      edges { node { rawText myPermissions } }
    }
  }
"""
NOTES = """
  query ($corpus: ID!, $first: Int) {
    corpus(id: $corpus) {
      notes(first: $first) { edges { node { title myPermissions } } }
    }
  }
"""
CORPUSES = """
  query ($first: Int) {
    corpuses(first: $first) { edges { node { title myPermissions } } }
  }
"""
EXTRACTS = """
  query ($first: Int) {
    extracts(first: $first) { edges { node { name documentCount } } }
  }
"""
REMOVE = """
  mutation ($ids: [String]) { removeRelationships(relationshipIds: $ids) { ok } }
"""


class BulkCheckCase(TestCase):
    """A corpus with one annotation, note and relationship in each of its documents."""

    PAGE = 6

    owner: User
    colleague: User
    editor: User
    corpus: Corpus
    documents: list[Document]

    @classmethod
    def setUpTestData(cls):
        for name in ("owner", "colleague", "editor"):
            setattr(cls, name, User.objects.create_user(f"bulk-{name}"))
        cls.corpus = Corpus.objects.create(title="Matter", creator=cls.owner)
        set_permissions_for_obj_to_user(cls.colleague, cls.corpus, [P.READ])
        set_permissions_for_obj_to_user(cls.editor, cls.corpus, [P.CRUD])
        cls.documents = []
        for number in range(cls.PAGE):
            document = Document.objects.create(title=f"D{number}", creator=cls.owner)
            DocumentPath.objects.create(
                document=document,
                corpus=cls.corpus,
                creator=cls.owner,
                path=f"/{number}",
                version_number=1,
            )
            about = {"document": document, "corpus": cls.corpus, "creator": cls.owner}
            Annotation.objects.create(raw_text=f"A{number}", **about)
            Note.objects.create(title=f"N{number}", content="text", **about)
            Relationship.objects.create(**about)
            cls.documents.append(document)
        for document in cls.documents[:-1]:
            set_permissions_for_obj_to_user(cls.editor, document, [P.CRUD])

    def ask(self, query, user, first, **variables):
        """The nodes of a page, and how many queries it takes on warm caches."""
        for _ in range(2):
            with CaptureQueriesContext(connection) as queries:
                data = execute_as(
                    User.objects.get(pk=user.pk),
                    query,
                    first=first,
                    corpus=to_global_id("CorpusType", self.corpus.pk),
                    **variables,
                )
        (page,) = data.values()
        page = page.get("notes", page)
        return [edge["node"] for edge in page["edges"]], len(queries)


class MyPermissionsTests(BulkCheckCase):
    def test_a_longer_page_takes_no_more_queries(self):
        for query in (ANNOTATIONS, NOTES):
            for user in (self.owner, self.colleague, self.editor):
                with self.subTest(query=query.split()[6], user=user.username):
                    few, small = self.ask(query, user, 2)
                    many, large = self.ask(query, user, self.PAGE)
                    self.assertEqual((len(few), len(many)), (2, self.PAGE))
                    self.assertLessEqual(large, small)

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_nor_does_it_behind_walls(self):
        walled, held = self.documents[0], self.documents[1]
        barriers.screen("Memo", objects=[walled], parties=[self.editor])
        frozen = ["documents.update_document", "documents.remove_document"]
        barriers.hold("Hold", objects=[held], permissions=frozen)
        for query, prefix in ((ANNOTATIONS, "rawText"), (NOTES, "title")):
            _, small = self.ask(query, self.editor, 2)
            nodes, large = self.ask(query, self.editor, self.PAGE)
            with self.subTest(prefix):
                self.assertLessEqual(large, small)
                rights = {node[prefix][1:]: node["myPermissions"] for node in nodes}
                self.assertNotIn("0", rights)
                self.assertFalse([r for r in rights["1"] if r.startswith("update")])
                self.assertTrue([r for r in rights["2"] if r.startswith("update")])

    def test_nor_does_a_list_without_pages(self):
        for number in range(1, self.PAGE):
            Note.objects.create(
                title=f"More {number}",
                document=self.documents[1],
                corpus=self.corpus,
                creator=self.owner,
            )

        def ask(query, **variables):
            for _ in range(2):
                user = User.objects.get(pk=self.owner.pk)
                with CaptureQueriesContext(connection) as queries:
                    data = execute_as(user, query, **variables)
            (found,) = data.values()
            rows = found["allNotes"] if "allNotes" in found else found
            return [row["myPermissions"] for row in rows], len(queries)

        found = """
          query ($limit: Int) {
            %s(textSearch: "%s", limit: $limit) { myPermissions }
          }
        """
        notes = """
          query ($id: ID!, $corpus: ID!) {
            document(id: $id, corpusId: $corpus) { allNotes { myPermissions } }
          }
        """
        corpus = to_global_id("CorpusType", self.corpus.pk)
        short, long = (
            {"id": to_global_id("DocumentType", d.pk), "corpus": corpus}
            for d in self.documents[:2]
        )
        for query, one, all_of_them in (
            (found % ("discoverDocuments", "D"), {"limit": 1}, {"limit": 25}),
            (found % ("discoverAnnotations", "A"), {"limit": 1}, {"limit": 25}),
            (notes, short, long),
        ):
            with self.subTest(query=query.split()[4]):
                few, small = ask(query, **one)
                many, large = ask(query, **all_of_them)
                self.assertEqual((len(few), len(many)), (1, self.PAGE))
                self.assertEqual(few, many[:1])
                self.assertLessEqual(large, small)

    def test_each_row_has_the_rights_of_its_own_document(self):
        nodes, _ = self.ask(ANNOTATIONS, self.editor, self.PAGE)
        rights = {node["rawText"]: set(node["myPermissions"]) for node in nodes}
        change = {"update_annotation", "remove_annotation"}
        self.assertLessEqual(change, rights["A0"])
        # The editor of the corpus was not given the last document itself.
        self.assertEqual(rights[f"A{self.PAGE - 1}"], {"read_annotation"})
        nodes, _ = self.ask(ANNOTATIONS, self.colleague, self.PAGE)
        self.assertEqual(
            {tuple(node["myPermissions"]) for node in nodes}, {("read_annotation",)}
        )

    def test_an_author_without_stored_grants_is_told_their_rights(self):
        """Authorship is a right of its own. It used to be left out of the answer."""
        nodes, _ = self.ask(CORPUSES, self.owner, 10)
        (rights,) = (n["myPermissions"] for n in nodes if n["title"] == "Matter")
        self.assertLessEqual(
            {"read_corpus", "update_corpus", "remove_corpus", "permission_corpus"},
            set(rights),
        )
        nodes, _ = self.ask(CORPUSES, self.colleague, 10)
        (rights,) = (n["myPermissions"] for n in nodes if n["title"] == "Matter")
        self.assertEqual(rights, ["read_corpus"])


class ManyDocumentsTests(BulkCheckCase):
    """Rows in as many documents. Each used to look its document up by itself."""

    PAGE = 50

    def cost(self, ask, model, rows, action=None):
        user = User.objects.get(pk=self.editor.pk)
        rows = model.objects.filter(pk__in=[row.pk for row in rows])
        with CaptureQueriesContext(connection) as queries:
            if ask == "rights":
                answers = {
                    pk for pk, held in BaseService.rights(rows, user).items() if held
                }
            else:
                answers = {row.pk for row in BaseService.allowed(rows, user, action)}
        return answers, len(queries)

    def test_fifty_rows_take_the_queries_of_five(self):
        for model in (Annotation, Relationship, Note):
            rows = list(model.objects.order_by("pk"))
            self.assertEqual(len({row.document_id for row in rows}), self.PAGE)
            for ask, action in (
                ("rights", None),
                ("allowed", P.UPDATE),
                ("allowed", P.DELETE),
            ):
                with self.subTest(model=model.__name__, ask=ask, action=action):
                    few, small = self.cost(ask, model, rows[:5], action)
                    many, large = self.cost(ask, model, rows, action)
                    self.assertEqual(len(few), 5)
                    # The editor may read the last document, but not change it.
                    unchanged = 0 if ask == "rights" else 1
                    self.assertEqual(len(many), self.PAGE - unchanged)
                    self.assertEqual(small, large)

    def test_nor_do_the_own_notes_of_an_author_behind_a_hold(self):
        """Authorship needs no parent, but a hold on one still counts."""
        Note.objects.update(creator=self.editor)
        notes = list(Note.objects.order_by("pk"))
        frozen = ["documents.update_document", "annotations.remove_note"]
        barriers.hold("Hold", objects=self.documents[:3], permissions=frozen)
        with override_settings(WALLS_ENFORCE_WALLS=True):
            few, small = self.cost("rights", Note, notes[:5])
            many, large = self.cost("rights", Note, notes)
            held = BaseService.rights(notes, self.editor)
        self.assertEqual((len(few), len(many)), (5, self.PAGE))
        self.assertLessEqual(large, small)
        for number, note in enumerate(notes):
            changes = held[note.pk] & {P.UPDATE, P.DELETE}
            self.assertEqual(changes, set() if number < 3 else {P.UPDATE, P.DELETE})

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_nor_do_more_rows_take_more_behind_walls(self):
        """The rule for annotations asks both parents for more than was asked of it."""
        frozen = ["documents.update_document", "documents.remove_document"]
        barriers.hold("Hold", objects=[self.documents[0]], permissions=frozen)
        barriers.screen("Memo", objects=[self.documents[1]], parties=[self.editor])
        Corpus.objects.filter(pk=self.corpus.pk).update(allow_comments=True)
        for model in (Annotation, Relationship):
            rows = list(model.objects.order_by("pk"))
            for action, closed in ((P.UPDATE, 2), (P.CRUD, 2), (P.COMMENT, 1)):
                with self.subTest(model=model.__name__, action=action):
                    self.cost("allowed", model, rows[:1], action)  # Warm the caches.
                    few, small = self.cost("allowed", model, rows[:5], action)
                    many, large = self.cost("allowed", model, rows, action)
                    self.assertEqual(small, large)
                    # The last document is not the editor's to change.
                    self.assertEqual(len(few), 5 - closed)
                    self.assertEqual(len(many), self.PAGE - closed - 1)
                    self.assertNotIn(rows[1].pk, many)

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_nor_when_a_wall_names_a_right_to_the_analysis_behind_each(self):
        analyzer = Analyzer.objects.create(
            id="bulk", task_name="not.used", creator=self.owner
        )
        rows = list(Annotation.objects.order_by("pk"))
        for row in rows:
            row.created_by_analysis = Analysis.objects.create(
                analyzer=analyzer, analyzed_corpus=self.corpus, creator=self.editor
            )
        Annotation.objects.bulk_update(rows, ["created_by_analysis"])
        held = rows[0].created_by_analysis
        barriers.hold("Hold", objects=[held], permissions=["analyzer.publish_analysis"])

        def wall_lookups(number: int) -> int:
            with CaptureQueriesContext(connection) as queries:
                held = BaseService.rights(rows[:number], self.editor)
            self.assertTrue(all(held.values()))
            return sum("walls_" in query["sql"] for query in queries)

        self.assertEqual(wall_lookups(5), wall_lookups(self.PAGE))

    def test_an_outdated_parent_on_a_row_does_not_decide(self):
        row = Annotation.objects.select_related("document", "corpus").first()
        assert row is not None and row.corpus is not None and row.document is not None
        set_permissions_for_obj_to_user(self.colleague, row.document, [P.READ])
        for stored in (True, False):
            Corpus.objects.filter(pk=self.corpus.pk).update(allow_comments=stored)
            row.corpus.allow_comments = not stored
            held = BaseService.rights([row], self.colleague)[row.pk]
            self.assertEqual(P.COMMENT in held, stored)
            self.assertEqual(row.user_can(self.colleague, P.COMMENT), stored)

    def test_the_answers_are_those_of_a_single_check(self):
        for model in (Annotation, Relationship):
            rows = model.objects.all()
            for user in (self.owner, self.colleague, self.editor, AnonymousUser()):
                held = BaseService.rights(rows, user)
                for action in (P.READ, P.UPDATE, P.DELETE, P.COMMENT):
                    with self.subTest(
                        model=model.__name__, user=str(user), action=action
                    ):
                        one_by_one = {
                            row.pk
                            for row in rows
                            if type(row).objects.get(pk=row.pk).user_can(user, action)
                        }
                        listed = BaseService.allowed(rows, user, action)
                        self.assertEqual({row.pk for row in listed}, one_by_one)
                        self.assertEqual(
                            {pk for pk, may in held.items() if action in may},
                            one_by_one,
                        )


class ExtractDocumentCountTests(BulkCheckCase):
    def test_it_counts_what_the_viewer_can_read(self):
        fieldset = Fieldset.objects.create(name="Fields", creator=self.owner)
        for number in range(4):
            extract = Extract.objects.create(
                name=f"E{number}",
                corpus=self.corpus,
                fieldset=fieldset,
                creator=self.owner,
            )
            extract.documents.set(self.documents[number:])
            set_permissions_for_obj_to_user(self.editor, extract, [P.READ])
        for user, unreadable in ((self.owner, 0), (self.editor, 1)):
            _, small = self.ask(EXTRACTS, user, 2)
            nodes, large = self.ask(EXTRACTS, user, 4)
            self.assertEqual(
                {node["name"]: node["documentCount"] for node in nodes},
                {f"E{n}": self.PAGE - n - unreadable for n in range(4)},
            )
            self.assertLessEqual(large, small)


class BatchTests(BulkCheckCase):
    def remove(self, user, rows):
        ids = [to_global_id("RelationshipType", row.pk) for row in rows]
        return execute_as(user, REMOVE, ids=ids)["removeRelationships"]["ok"]

    def test_a_batch_with_a_forbidden_row_deletes_nothing(self):
        rows = list(Relationship.objects.order_by("document__title"))
        # The last one is in the document that the editor was not given.
        with self.assertLogs(
            "opencontractserver.shared.services.authorization", "INFO"
        ) as logs:
            self.assertFalse(self.remove(self.editor, rows))
        (denial,) = logs.output
        self.assertIn(f"object=annotations.Relationship:{rows[-1].pk}", denial)
        self.assertEqual(Relationship.objects.count(), self.PAGE)

        self.assertTrue(self.remove(self.editor, rows[:-1]))
        self.assertEqual(Relationship.objects.get(), rows[-1])
        self.assertFalse(self.remove(self.colleague, rows[-1:]))

    def test_a_missing_or_malformed_id_refuses_the_batch(self):
        pks = [document.pk for document in self.documents]

        def found(ids, user=self.owner, action=P.UPDATE):
            return BaseService.get_all_or_none(Document, ids, user, action)

        self.assertEqual(set(found(pks)), set(self.documents))
        self.assertEqual(set(found([str(pk) for pk in pks])), set(self.documents))
        self.assertEqual(list(found([])), [])
        for ids in ([*pks, 0], [*pks, "x"], [*pks, None]):
            self.assertIsNone(found(ids))
        self.assertIsNone(found(pks, self.colleague, P.READ))
        self.assertIsNone(found(pks, AnonymousUser()))

    def test_rows_that_nobody_may_change_are_never_allowed(self):
        link = DocumentRelationship.objects.create(
            source_document=self.documents[0],
            target_document=self.documents[-1],
            corpus=self.corpus,
            creator=self.editor,
            relationship_type="NOTES",
        )
        links = DocumentRelationship.objects.filter(pk=link.pk)
        paths = DocumentPath.objects.filter(corpus=self.corpus)
        # Its author cannot change the document at one end of the link.
        self.assertFalse(BaseService.allowed(links, self.editor, P.UPDATE).exists())
        self.assertTrue(BaseService.allowed(links, self.owner, P.UPDATE).exists())
        self.assertFalse(BaseService.allowed(paths, self.owner, P.UPDATE).exists())
        self.assertEqual(
            BaseService.allowed(paths, self.owner, P.READ).count(), self.PAGE
        )

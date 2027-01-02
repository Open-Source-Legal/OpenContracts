"""The parts that a rule is made of: the query and the check say the same.

``test_rights_of_lists.py`` and ``test_random_worlds.py`` compare them for the rules of all
models. Here it is about putting parts together.
"""

from itertools import product
from types import SimpleNamespace
from typing import Any, ClassVar

from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from walls import barriers

from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import (
    Annotation,
    Note,
    StructuralAnnotationSet,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.extracts.models import Extract, Fieldset
from opencontractserver.shared.request_memo import answering
from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization import annotation_rights, notes
from opencontractserver.shared.services.authorization.actions import INHERITED
from opencontractserver.shared.services.authorization.parents import BY_ID, ON_ROW
from opencontractserver.shared.services.authorization.policies import rights
from opencontractserver.shared.services.authorization.rules import (
    ADMINISTRATOR,
    AUTHOR,
    NOBODY,
    OWN_RIGHTS,
    SIGNED_IN,
    WHOEVER_READS_IT,
    EachOf,
    For,
    OwnerOf,
    Rule,
    Unwalled,
    Via,
    Where,
    Without,
    via_any,
)
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)


class RuleTests(TestCase):
    people: ClassVar[list[Any]]
    corpuses: ClassVar[list[Corpus]]
    documents: ClassVar[list[Document]]

    @classmethod
    def setUpTestData(cls):
        owner, editor = (User.objects.create_user(name) for name in ("o", "e"))
        admin = User.objects.create_superuser("a", password="x")
        cls.people = [owner, editor, admin, AnonymousUser()]
        cls.corpuses = [
            Corpus.objects.create(title=title, creator=owner) for title in "AB"
        ]
        cls.documents = [
            Document.objects.create(title=title, creator=owner) for title in "AB"
        ]
        grant(editor, cls.corpuses[0], [P.READ, P.UPDATE])
        grant(editor, cls.documents[0], [P.CRUD])
        for corpus, document, author in product(
            [*cls.corpuses, None], cls.documents, (owner, editor)
        ):
            Note.objects.create(
                title="N", corpus=corpus, document=document, creator=author
            )

    def found(self, rule: Rule, user: Any, action: P = P.UPDATE) -> set[int]:
        """The notes that the rule is about. Both ways to ask have to find the same."""
        with answering(SimpleNamespace()):
            rows = Note.objects.filter(rule.where(Note, user, action))
            listed = set(rows.values_list("pk", flat=True))
            checked = {
                note.pk
                for note in Note.objects.all()
                if rule.allows(user, note, action)
            }
        self.assertEqual(listed, checked)
        return listed

    def count(self, rule: Rule, *args: Any) -> list[int]:
        return [len(self.found(rule, user, *args)) for user in self.people]

    def test_each_part(self):
        owner, editor, admin, visitor = self.people
        corpus = self.corpuses[0]
        for name, rule, expected in (
            ("nobody", NOBODY, [0, 0, 0, 0]),
            ("whoever reads it", WHOEVER_READS_IT, [12, 12, 12, 12]),
            ("signed in", SIGNED_IN, [12, 12, 12, 0]),
            ("administrator", ADMINISTRATOR, [0, 0, 12, 0]),
            ("author", AUTHOR, [6, 6, 0, 0]),
            ("via the corpus", Via("corpus"), [8, 4, 0, 0]),
            ("another right there", Via("corpus", P.DELETE), [8, 0, 0, 0]),
            ("of no corpus", Without("corpus"), [4, 4, 4, 4]),
            ("or of none", via_any("corpus"), [12, 8, 4, 4]),
            ("a value", Where("corpus_id", corpus.pk), [4, 4, 4, 4]),
            ("a value there", Where("corpus__title", "A"), [4, 4, 4, 4]),
            ("owner of it", OwnerOf("corpus", P.PERMISSION), [8, 0, 0, 0]),
            ("no wall", Unwalled(corpus="corpus"), [12, 12, 12, 12]),
        ):
            with self.subTest(name):
                self.assertEqual(self.count(rule), expected)

    def test_what_is_open_to_all_wins_over_any_other_part(self):
        """Django leaves an empty condition out of ``|``."""
        for everyone in (WHOEVER_READS_IT, Unwalled(corpus="corpus"), ~NOBODY):
            self.assertEqual(self.count(everyone | AUTHOR), [12] * 4)
            self.assertEqual(self.count(AUTHOR | everyone), [12] * 4)
            self.assertEqual(self.count(everyone & AUTHOR), [6, 6, 0, 0])
            self.assertEqual(self.count(~everyone), [0] * 4)
            self.assertEqual(self.count(~everyone | AUTHOR), [6, 6, 0, 0])

    def test_all_combinations_of_two(self):
        parts = (
            NOBODY,
            WHOEVER_READS_IT,
            ADMINISTRATOR,
            AUTHOR,
            OWN_RIGHTS,
            Via("corpus"),
            Without("corpus"),
            Where("document_id", self.documents[0].pk),
        )
        for one, other in product(parts, repeat=2):
            for rule in (one & other, one | other, one & ~other, ~(one | other)):
                with self.subTest(one=type(one), other=type(other)):
                    self.count(rule)

    def test_actions(self):
        """A bundle takes each of its actions, by the rule for that one."""
        rule = For([P.DELETE], AUTHOR, Via("document"))
        each = EachOf(rule, INHERITED)
        owner, editor = self.people[:2]
        self.assertEqual(len(self.found(rule, editor, P.DELETE)), 6)
        self.assertEqual(len(self.found(rule, editor, P.UPDATE)), 6)
        # As an action of its own, CRUD takes the document only.
        self.assertEqual(len(self.found(rule, editor, P.CRUD)), 6)
        self.assertEqual(len(self.found(each, editor, P.CRUD)), 3)
        self.assertEqual(len(self.found(each, owner, P.CRUD)), 6)
        self.assertEqual(
            self.found(each, editor, P.EDIT), self.found(each, editor, P.UPDATE)
        )
        for other in (P.PERMISSION, P.PUBLISH):
            self.assertEqual(self.count(each, other), [0] * 4)
        self.assertEqual(
            self.found(each, owner, P.READ), self.found(rule, owner, P.READ)
        )

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_wall_around_what_a_row_belongs_to(self):
        owner = self.people[0]
        barriers.hold("Hold", self.corpuses[:1], ["corpuses.update_corpus"])
        mine = AUTHOR & Unwalled(corpus="corpus")
        self.assertEqual(len(self.found(mine, owner, P.UPDATE)), 4)
        self.assertEqual(len(self.found(mine, owner, P.READ)), 6)
        self.assertEqual(len(self.found(Via("corpus"), owner, P.UPDATE)), 4)

    def test_what_a_rule_goes_by(self):
        """It follows from the parts, so nobody has to keep it up to date by hand."""
        self.assertEqual(
            notes.CHANGES.facts(), {"creator_id", "document_id", "corpus_id"}
        )
        self.assertEqual(
            annotation_rights.CHANGES.facts(),
            {
                "document_id",
                "corpus_id",
                "structural",
                "structural_set_id",
                "creator_id",
                "created_by_analysis_id",
                "created_by_extract_id",
            },
        )
        self.assertEqual((OWN_RIGHTS & AUTHOR).facts(), {"pk", "creator_id"})
        steps = {path.steps for path in annotation_rights.CHANGES.paths()}
        self.assertIn(("created_by_analysis", "analyzed_corpus"), steps)

    def test_a_page_costs_the_same_for_more_rows(self):
        owner, editor = self.people[:2]
        Annotation.objects.bulk_create(
            Annotation(document=document, corpus=corpus, creator=owner, page=1)
            for document, corpus in product(self.documents, self.corpuses)
            for _ in range(5)
        )
        for model in (Annotation, Note):
            costs = []
            for rows in (model.objects.all()[:2], model.objects.all()):
                with (
                    answering(SimpleNamespace()),
                    CaptureQueriesContext(connection) as queries,
                ):
                    rights(list(rows), editor)
                costs.append(len(queries))
            self.assertLessEqual(costs[1], costs[0] + 1, model)

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_page_of_parser_output_costs_the_same_for_more_rows(self):
        owner, _, admin, _ = self.people
        rows = []
        for number in range(8):
            structure = StructuralAnnotationSet.objects.create(
                content_hash=f"set-{number}"
            )
            Document.objects.create(
                title="Lease",
                creator=owner,
                is_public=True,
                structural_annotation_set=structure,
            )
            rows.append(
                Annotation.objects.create(
                    raw_text="Rent",
                    structural=True,
                    structural_set=structure,
                    creator=owner,
                )
            )
        held = Document.objects.get(structural_annotation_set=rows[0].structural_set)
        barriers.hold("Hold", objects=[held], permissions=["documents.update_document"])

        def asked(page):
            with CaptureQueriesContext(connection) as queries:
                with answering(SimpleNamespace()):
                    answers = rights(page, admin)
            return len(queries), {pk: P.UPDATE in may for pk, may in answers.items()}

        asked(rows)  # Fills the caches of content types and permissions.
        few, _ = asked(rows[:2])
        many, answers = asked(rows)
        self.assertEqual(many, few)
        self.assertEqual(answers, {row.pk: row != rows[0] for row in rows})

    def test_the_author_of_what_an_extract_made_has_no_say_by_that(self):
        """Whoever set the run off is its author, and may only read the extract."""
        owner, editor = self.people[:2]
        corpus, document = self.corpuses[0], self.documents[0]
        grant(editor, corpus, [P.CRUD])
        made = {
            name: source
            for name, source in (
                (
                    "created_by_extract",
                    Extract.objects.create(
                        name="E",
                        corpus=corpus,
                        creator=owner,
                        fieldset=Fieldset.objects.create(name="F", creator=owner),
                    ),
                ),
                (
                    "created_by_analysis",
                    Analysis.objects.create(
                        analyzer=Analyzer.objects.create(
                            id="rules", task_name="rules.task", creator=owner
                        ),
                        analyzed_corpus=corpus,
                        creator=owner,
                    ),
                ),
            )
        }
        for field, source in made.items():
            grant(editor, source, [P.READ])
            row = Annotation.objects.create(
                raw_text="Rent",
                document=document,
                corpus=corpus,
                creator=editor,
                **{field: source},
            )
            may = field == "created_by_analysis"
            with self.subTest(field):
                self.assertTrue(row.user_can(editor, P.READ))
                self.assertIs(row.user_can(editor, P.UPDATE), may)
                listed = BaseService.allowed(
                    Annotation.objects.filter(pk=row.pk), editor, P.UPDATE
                )
                self.assertIs(listed.exists(), may)

    def test_a_parent_of_the_row_or_of_the_request(self):
        """A page of annotations has few parents. Each is looked up once."""
        pages = [list(Note.objects.all()), list(Note.objects.all())]
        with answering(SimpleNamespace()):
            with self.assertNumQueries(1):
                for rows in pages:
                    found = BY_ID.many(rows, "corpus")
                    self.assertCountEqual(found, self.corpuses)
                self.assertEqual(
                    {BY_ID.one(row, "corpus") for row in pages[0]},
                    {*self.corpuses, None},
                )
            with self.assertNumQueries(2):
                for rows in pages:
                    ON_ROW.many(rows, "corpus")
                    self.assertEqual(len({row.corpus for row in rows}), 3)

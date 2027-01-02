"""Deleting or copying a row reaches other rows. Those take the same rights.

``test_deletion.py`` is about a legal hold on a document or a corpus. Here it is about
rows of other people, and about walls around the rows that go along themselves.
"""

from typing import Any, ClassVar
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from walls import barriers

from opencontractserver.annotations.models import (
    Annotation,
    AnnotationLabel,
    AuthorityRelationship,
    Note,
    Relationship,
)
from opencontractserver.annotations.services import LabelService
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentRelationship
from opencontractserver.enrichment.authorities import (
    AuthorityCorpusBootstrapper,
    AuthoritySection,
)
from opencontractserver.enrichment.authority_sources import (
    RelationshipType,
    SourceRelationship,
)
from opencontractserver.extracts.models import Column, Extract, Fieldset
from opencontractserver.llms.tools.core_tools.corpus_references import (
    bootstrap_authority_corpus,
)
from opencontractserver.shared.services.authorization.deletion import reaching_a_hold
from opencontractserver.tests.helpers import execute_as
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)

User = get_user_model()
enforced = override_settings(WALLS_ENFORCE_WALLS=True)


def gid(row) -> str:
    return to_global_id(f"{type(row).__name__}Type", row.pk)


class MatterCase(TestCase):
    """``alice`` and ``bob`` work on a matter of ``owner``."""

    owner: ClassVar[Any]
    alice: ClassVar[Any]
    bob: ClassVar[Any]
    corpus: ClassVar[Corpus]
    document: ClassVar[Document]

    @classmethod
    def setUpTestData(cls):
        for name in ("owner", "alice", "bob"):
            setattr(cls, name, User.objects.create_user(f"along-{name}"))
        cls.corpus = Corpus.objects.create(title="Matter", creator=cls.owner)
        cls.document = cls.corpus.add_document(
            document=Document.objects.create(title="Lease", creator=cls.owner),
            user=cls.owner,
        )[0]
        for person in (cls.alice, cls.bob):
            grant(person, cls.corpus, [P.READ, P.CREATE])
            grant(person, cls.document, [P.READ])


class RepliesToANoteTests(MatterCase):
    """Whoever wrote a note may delete it. The answers of others are not theirs."""

    def write(self, user, title, parent=None) -> Note:
        data = execute_as(
            user,
            """mutation ($document: ID!, $corpus: ID!, $parent: ID, $title: String!) {
                createNote(documentId: $document, corpusId: $corpus, parentId: $parent,
                           title: $title, content: "x") { ok message obj { id } } }""",
            document=gid(self.document),
            corpus=gid(self.corpus),
            parent=parent and gid(parent),
            title=title,
        )["createNote"]
        self.assertTrue(data["ok"], data["message"])
        return Note.objects.get(title=title)

    def delete(self, user, note) -> None:
        data = execute_as(
            user,
            "mutation ($id: String!) { deleteNote(id: $id) { ok } }",
            id=gid(note),
        )
        self.assertTrue(data["deleteNote"]["ok"])

    def test_they_stay_with_the_answers_to_them(self):
        question = self.write(self.alice, "Question")
        answer = self.write(self.bob, "Answer", question)
        follow_up = self.write(self.alice, "Follow-up", answer)
        self.assertFalse(answer.user_can(self.alice, P.DELETE))

        self.delete(self.alice, question)
        self.assertFalse(Note.objects.filter(pk=question.pk).exists())
        answer.refresh_from_db()
        follow_up.refresh_from_db()
        self.assertIsNone(answer.parent)
        self.assertEqual(follow_up.parent, answer)
        self.assertTrue(answer.user_can(self.bob, P.READ))

    def test_they_stay_if_the_author_has_lost_the_corpus(self):
        question = self.write(self.alice, "Question")
        answer = self.write(self.bob, "Answer", question)
        for row in (self.corpus, self.document):
            grant(self.alice, row, [])
        self.assertFalse(answer.user_can(self.alice, P.READ))
        self.delete(self.alice, question)
        self.assertTrue(Note.objects.filter(pk=answer.pk).exists())

    @enforced
    def test_one_on_hold_stays(self):
        question = self.write(self.alice, "Question")
        answer = self.write(self.bob, "Answer", question)
        barriers.hold("Hold", objects=[answer], permissions=["annotations.remove_note"])
        self.delete(self.alice, question)
        self.assertTrue(Note.objects.filter(pk=answer.pk).exists())


class LinksBetweenAuthoritiesTests(MatterCase):
    """They belong to the installation, whoever imports the text of an authority."""

    KEY = "dgcl:145"
    admin: ClassVar[Any]

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.admin = User.objects.create_superuser("along-admin", password="x")

    def setUp(self):
        self.link = AuthorityRelationship.objects.create(
            source_key=self.KEY,
            target_key="dgcl:102",
            relationship_type=RelationshipType.AMENDS,
            source="provider",
            origin="provider",
            verified=True,
            metadata={"basis": "official"},
        )

    def links(self) -> dict[str, bool]:
        rows = AuthorityRelationship.objects.filter(source_key=self.KEY)
        return dict(rows.values_list("target_key", "verified"))

    def bring_in(self, user, *targets, verified=False) -> dict:
        declared = tuple(
            SourceRelationship(target, RelationshipType.AMENDS, verified=verified)
            for target in targets
        )
        section = AuthoritySection(self.KEY, "145", "Text", relationships=declared)
        return AuthorityCorpusBootstrapper().bootstrap(
            creator_id=user.pk, corpus_title="Delaware", sections=[section]
        )

    def test_a_tool_that_declares_none_removes_none(self):
        result = bootstrap_authority_corpus(
            creator_id=self.alice.pk,
            corpus_title="Mine",
            sections=[{"key": self.KEY, "heading": "145", "text": "Text"}],
        )
        self.assertEqual(result["documents_created"], 1)
        self.assertEqual(self.links(), {"dgcl:102": True})

    def test_others_add_what_is_missing_and_change_nothing(self):
        self.bring_in(self.alice, "dgcl:102", "dgcl:220")
        self.assertEqual(self.links(), {"dgcl:102": True, "dgcl:220": False})
        self.link.refresh_from_db()
        self.assertEqual(self.link.metadata, {"basis": "official"})
        # Not even what they have added themselves.
        self.bring_in(self.alice, "dgcl:102", "dgcl:220", verified=True)
        self.bring_in(self.alice)
        self.assertEqual(self.links(), {"dgcl:102": True, "dgcl:220": False})

    def test_an_authority_administrator_replaces_them(self):
        self.bring_in(self.admin, "dgcl:220")
        self.assertEqual(self.links(), {"dgcl:220": False})
        self.bring_in(self.admin, "dgcl:220", verified=True)
        self.assertEqual(self.links(), {"dgcl:220": True})
        self.bring_in(self.admin)
        self.assertEqual(self.links(), {})


@enforced
class RowsWithALabelTests(MatterCase):
    """A label takes along all rows that carry it."""

    label: AnnotationLabel

    def setUp(self):
        by = {"creator": self.owner}
        self.label = AnnotationLabel.objects.create(text="Rent", **by)
        other = self.corpus.add_document(
            document=Document.objects.create(title="Annex", **by), user=self.owner
        )[0]
        place = {"document": self.document, "corpus": self.corpus, **by}
        self.rows = [
            Annotation.objects.create(
                annotation_label=self.label, raw_text="1,000", **place
            ),
            Relationship.objects.create(relationship_label=self.label, **place),
            DocumentRelationship.objects.create(
                source_document=self.document,
                target_document=other,
                corpus=self.corpus,
                relationship_type="RELATIONSHIP",
                annotation_label=self.label,
                **by,
            ),
        ]

    def delete_label(self, field="deleteAnnotationLabel") -> bool:
        ids = f'id: "{gid(self.label)}"'
        if field != "deleteAnnotationLabel":
            ids = f'annotationLabelIdsToDelete: ["{gid(self.label)}"]'
        data = execute_as(self.owner, f"mutation {{ {field}({ids}) {{ ok }} }}")
        return data[field]["ok"]

    def assert_all_there(self):
        for row in (self.label, *self.rows):
            self.assertTrue(type(row).objects.filter(pk=row.pk).exists(), row)

    def test_it_stays_while_one_of_them_is_on_hold(self):
        for row in self.rows[:2]:  # No hold can name a link between documents.
            name = f"{row._meta.app_label}.remove_{row._meta.model_name}"
            with self.subTest(row=row._meta.label):
                hold = barriers.hold("Hold", objects=[row], permissions=[name])
                self.assertFalse(row.user_can(self.owner, P.DELETE))
                for field in (
                    "deleteAnnotationLabel",
                    "deleteMultipleAnnotationLabels",
                ):
                    self.assertFalse(self.delete_label(field))
                self.assert_all_there()
                hold.delete()

    def test_it_stays_while_one_of_them_is_walled_off(self):
        for row in self.rows:
            with self.subTest(row=row._meta.label):
                wall = barriers.screen("Screen", objects=[row], parties=[self.owner])
                self.assertFalse(self.delete_label())
                self.assert_all_there()
                wall.delete()

    def test_it_stays_while_something_below_one_of_them_is_on_hold(self):
        place = {"document": self.document, "corpus": self.corpus}
        below = self.rows[0]
        for text in ("Item", "Part of the item"):
            below = Annotation.objects.create(
                raw_text=text, parent=below, creator=self.owner, **place
            )
        names = ["annotations.remove_annotation"]
        hold = barriers.hold("Hold", objects=[below], permissions=names)
        self.assertFalse(self.delete_label())
        self.assert_all_there()
        hold.delete()
        self.assertTrue(self.delete_label())
        self.assertFalse(Annotation.objects.filter(document=self.document).exists())

    def test_it_stays_while_something_below_one_of_them_is_walled_off(self):
        item = Annotation.objects.create(
            raw_text="Item",
            parent=self.rows[0],
            document=self.document,
            corpus=self.corpus,
            creator=self.owner,
        )
        wall = barriers.screen("Screen", objects=[item], parties=[self.owner])
        self.assertFalse(self.delete_label())
        self.assert_all_there()
        wall.delete()
        self.assertTrue(self.delete_label())

    def test_a_new_name_is_no_question_of_deleting(self):
        names = ["annotations.remove_annotation"]
        barriers.hold("Hold", objects=[self.rows[0]], permissions=names)
        result = LabelService.require_change(self.owner, self.label.pk, P.UPDATE)
        self.assertTrue(result.ok, result.error)

    def test_it_goes_with_all_of_them_otherwise(self):
        self.assertTrue(self.delete_label())
        for row in (self.label, *self.rows):
            self.assertFalse(type(row).objects.filter(pk=row.pk).exists(), row)


class AnnotationsBelowAnotherTests(MatterCase):
    """An annotation takes those below it along, such as the items of a list."""

    @enforced
    def test_it_stays_while_one_of_them_is_behind_a_wall(self):
        place = {
            "document": self.document,
            "corpus": self.corpus,
            "creator": self.owner,
        }
        top = Annotation.objects.create(raw_text="List", **place)
        item = Annotation.objects.create(raw_text="Item", parent=top, **place)
        part = Annotation.objects.create(raw_text="Part", parent=item, **place)
        names = ["annotations.remove_annotation"]

        def remove() -> bool:
            data = execute_as(
                self.owner,
                """mutation ($id: String!) {
                    removeAnnotation(annotationId: $id) { ok } }""",
                id=gid(top),
            )
            return data["removeAnnotation"]["ok"]

        for name, raise_wall in {
            "hold": lambda: barriers.hold("W", objects=[part], permissions=names),
            "screen": lambda: barriers.screen(
                "W", objects=[part], parties=[self.owner]
            ),
            "restricted": lambda: barriers.restrict(
                "W", objects=[part], parties=[self.alice]
            ),
        }.items():
            with self.subTest(name):
                wall = raise_wall()
                self.assertFalse(remove())
                kept = Annotation.objects.filter(document=self.document)
                self.assertEqual(kept.count(), 3)
                wall.delete()
        self.assertTrue(remove())
        self.assertFalse(Annotation.objects.filter(document=self.document).exists())

    @enforced
    def test_what_it_costs_does_not_depend_on_how_many_there_are(self):
        place = {
            "document": self.document,
            "corpus": self.corpus,
            "creator": self.owner,
        }
        elsewhere = AnnotationLabel.objects.create(text="Elsewhere", creator=self.owner)
        barriers.screen("Elsewhere", objects=[elsewhere], parties=[self.owner])
        top = last = Annotation.objects.create(raw_text="List", **place)

        def cost() -> int:
            with CaptureQueriesContext(connection) as queries:
                self.assertIsNone(reaching_a_hold(self.owner, [top]))
            return len(queries)

        before = cost()
        for _ in range(5):
            last = Annotation.objects.create(raw_text="Item", parent=last, **place)
            Annotation.objects.bulk_create(
                Annotation(raw_text="Part", parent=last, **place) for _ in range(20)
            )
        self.assertEqual(cost(), before)
        with self.subTest("in a circle"):
            Annotation.objects.filter(pk=top.pk).update(parent=last)
            self.assertEqual(cost(), before)

    @enforced
    def test_the_refusal_names_the_one_that_was_to_be_deleted(self):
        place = {
            "document": self.document,
            "corpus": self.corpus,
            "creator": self.owner,
        }
        other, top = (
            Annotation.objects.create(raw_text=text, **place) for text in ("A", "B")
        )
        item = Annotation.objects.create(raw_text="Item", parent=top, **place)
        part = Annotation.objects.create(raw_text="Part", parent=item, **place)
        barriers.screen("W", objects=[part], parties=[self.owner])
        self.assertEqual(reaching_a_hold(self.owner, [other, top]), top)
        for row in (other, top):
            label = AnnotationLabel.objects.create(
                text=row.raw_text, creator=self.owner
            )
            Annotation.objects.filter(pk=row.pk).update(annotation_label=label)
        labels = list(AnnotationLabel.objects.filter(text__in=["A", "B"]))
        kept = reaching_a_hold(self.owner, labels)
        self.assertEqual(kept and kept.text, "B")


@enforced
class CopyOfASchemaTests(MatterCase):
    """A new iteration of an extract gets a copy of the schema, as its author sees it."""

    def test_a_column_behind_a_wall_is_left_out(self):
        schema = Fieldset.objects.create(name="Terms", creator=self.owner)
        shown, hidden = (
            Column.objects.create(
                name=name,
                query=f"What is the {name}?",
                fieldset=schema,
                output_type="str",
                creator=self.owner,
            )
            for name in ("rent", "settlement")
        )
        extract = Extract.objects.create(
            name="Run", corpus=self.corpus, fieldset=schema, creator=self.alice
        )
        grant(self.alice, schema, [P.READ])
        grant(self.alice, self.corpus, [P.READ, P.UPDATE])
        barriers.screen("Screen", objects=[hidden], parties=[self.alice])

        def iterate(overrides=None):
            with patch(
                "opencontractserver.tasks.extract_orchestrator_tasks.run_extract"
            ):
                return execute_as(
                    self.alice,
                    """mutation ($id: ID!, $overrides: GenericScalar) {
                        createExtractIteration(
                            sourceExtractId: $id, axis: "FIELDSET",
                            columnOverrides: $overrides, autoStart: false
                        ) { ok message obj { fieldset { fullColumnList { name query } } } }
                    }""",
                    id=gid(extract),
                    overrides=overrides,
                )["createExtractIteration"]

        # Naming it does not bring it back, and nobody says that it is there.
        for overrides in (None, {gid(hidden): {"query": "Anything"}}):
            with self.subTest(overrides=overrides):
                result = iterate(overrides)
                self.assertTrue(result["ok"], result["message"])
                self.assertEqual(
                    result["obj"]["fieldset"]["fullColumnList"],
                    [{"name": shown.name, "query": shown.query}],
                )
        copies = Column.objects.filter(creator=self.alice)
        self.assertEqual(set(copies.values_list("name", flat=True)), {shown.name})

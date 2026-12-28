"""A delete also takes what the database deletes along with the row."""

from typing import Any, ClassVar

from django.contrib.auth import get_user_model
from django.db.models.deletion import Collector
from django.test import TestCase
from walls import barriers

from opencontractserver.agents.models import AgentActionResult, AgentConfiguration
from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import (
    Annotation,
    CorpusReference,
    Relationship,
)
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
    CorpusActionExecution,
)
from opencontractserver.corpuses.services import DocumentLifecycleService
from opencontractserver.documents.document_service import DocumentService
from opencontractserver.documents.models import (
    Document,
    DocumentAnalysisRow,
    DocumentPath,
    DocumentRelationship,
    DocumentSummaryRevision,
)
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.shared.services.authorization.deletion import cascade_of
from opencontractserver.shared.services.base import BaseService
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.permissioning.test_ethical_wall_surfaces import (
    SurfaceCase,
)
from opencontractserver.tests.permissioning.test_ethical_walls import enforced
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

User = get_user_model()

DELETE = {
    Column: "mutation ($id: ID!) { deleteColumn(id: $id) { ok message } }",
    Extract: "mutation ($id: String!) { deleteExtract(id: $id) { ok message } }",
    Analysis: "mutation ($id: String!) { deleteAnalysis(id: $id) { ok message } }",
    Corpus: "mutation ($id: String!) { deleteCorpus(id: $id) { ok message } }",
    CorpusAction: """
        mutation ($id: String!) { deleteCorpusAction(id: $id) { ok message } }
    """,
}
DELETE_FIELD = """
    mutation ($id: ID!) { deleteMetadataColumn(columnId: $id) { ok message } }
"""


def delete(user, row, query="") -> tuple[bool, str]:
    model = type(row)
    row_id = to_global_id(f"{model.__name__}Type", row.pk)
    try:
        data = execute_as(user, query or DELETE[model], id=row_id)
    except AssertionError as refused:  # Some of them raise their refusals.
        return False, str(refused)
    (result,) = data.values()
    return result["ok"], result["message"]


class SharedColumnTests(TestCase):
    """Deleting a column deletes its values in every extract that uses the schema."""

    author: ClassVar[Any]
    colleague: ClassVar[Any]
    schema: ClassVar[Fieldset]
    column: ClassVar[Column]

    @classmethod
    def setUpTestData(cls):
        cls.author = User.objects.create_user("column-author")
        cls.colleague = User.objects.create_user("column-colleague")
        cls.schema = Fieldset.objects.create(name="Lease terms", creator=cls.author)
        cls.column = Column.objects.create(
            name="Rent", fieldset=cls.schema, creator=cls.author, output_type="str"
        )
        set_permissions_for_obj_to_user(cls.colleague, cls.schema, [P.READ])

    def value(self, extract, *, by) -> Datacell:
        return Datacell.objects.create(
            extract=extract,
            column=self.column,
            document=Document.objects.create(title="Lease", creator=by),
            data={"data": "1,000"},
            data_definition="str",
            creator=by,
        )

    def extract(self, creator) -> Extract:
        return Extract.objects.create(name="Run", fieldset=self.schema, creator=creator)

    def test_a_column_with_values_of_someone_else_stays(self):
        own = self.value(self.extract(self.author), by=self.author)
        run = self.extract(self.colleague)
        private = self.value(run, by=self.colleague)
        self.assertFalse(private.user_can(self.author, P.READ))

        ok, message = delete(self.author, self.column)
        self.assertFalse(ok)
        self.assertIn("cannot delete", message)
        self.assertEqual(set(self.column.extracted_datacells.all()), {own, private})

        # Reading them is not enough either.
        for row in (private, run, private.document):
            set_permissions_for_obj_to_user(self.author, row, [P.READ])
        self.assertTrue(private.user_can(self.author, P.READ))
        self.assertFalse(delete(self.author, self.column)[0])

        run.delete()
        self.assertTrue(delete(self.author, self.column)[0])
        self.assertFalse(Datacell.objects.exists())

    def test_the_author_deletes_a_column_that_only_they_use(self):
        self.value(self.extract(self.author), by=self.author)
        self.extract(self.colleague)  # No values yet, so nothing is lost.
        self.assertTrue(delete(self.author, self.column)[0])
        self.assertFalse(Column.objects.filter(pk=self.column.pk).exists())
        self.assertFalse(Datacell.objects.exists())

    def test_whoever_may_delete_the_extract_may_delete_its_values(self):
        """A colleague ran the author's extract, so the cells are the colleague's."""
        cell = self.value(self.extract(self.author), by=self.colleague)
        self.assertFalse(cell.user_can(self.author, P.DELETE))
        self.assertTrue(delete(self.author, self.column)[0])

    def test_a_value_without_an_extract_counts_too(self):
        self.value(None, by=self.colleague)
        self.assertFalse(delete(self.author, self.column)[0])
        self.assertTrue(Datacell.objects.exists())

    def test_only_the_author_is_told_why(self):
        self.value(self.extract(self.colleague), by=self.colleague)
        set_permissions_for_obj_to_user(self.colleague, self.schema, [P.CRUD])
        missing = Column(pk=0)
        self.assertEqual(
            delete(self.colleague, self.column), delete(self.colleague, missing)
        )


class HeldRecordsTests(SurfaceCase):
    """Each run and the corpus itself know something about ``document``."""

    rows: ClassVar[dict[str, Any]]

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        by = {"creator": cls.owner}
        on_document = {"document": cls.document, **by}
        analyzer = Analyzer.objects.create(id="held", task_name="not.used", **by)
        analysis = Analysis.objects.create(
            analyzer=analyzer, analyzed_corpus=cls.matter, **by
        )
        Annotation.objects.create(
            raw_text="found", analysis=analysis, corpus=cls.matter, **on_document
        )
        Relationship.objects.create(analysis=analysis, corpus=cls.matter, **on_document)
        DocumentAnalysisRow.objects.create(analysis=analysis, **on_document)

        schema = Fieldset.objects.create(name="Terms", **by)
        column = Column.objects.create(
            name="Rent", fieldset=schema, output_type="str", **by
        )
        extract = Extract.objects.create(
            name="Run", fieldset=schema, corpus=cls.matter, **by
        )
        Datacell.objects.create(
            extract=extract, column=column, data_definition="str", **on_document
        )

        action = CorpusAction.objects.create(
            name="Summarize",
            corpus=cls.matter,
            agent_config=AgentConfiguration.objects.create(name="Agent", **by),
            task_instructions="Summarize",
            trigger="add_document",
            **by,
        )
        AgentActionResult.objects.create(corpus_action=action, **on_document)
        CorpusActionExecution.objects.create(
            corpus_action=action,
            corpus=cls.matter,
            action_type="agent",
            trigger="add_document",
            queued_at=action.created,
            **on_document,
        )

        DocumentRelationship.objects.create(
            source_document=cls.sibling,
            target_document=cls.document,
            corpus=cls.matter,
            relationship_type="NOTES",
            data={"note": "See also"},
            **by,
        )
        DocumentSummaryRevision.objects.create(
            document=cls.document,
            corpus=cls.matter,
            author=cls.owner,
            version=1,
            snapshot="Summary",
            diff="",
        )
        cls.rows = {
            "analysis": analysis,
            "extract": extract,
            "column": column,
            "action": action,
            "field": cls.column,
            "corpus": cls.matter,
        }

    def attempt(self, name, user=None) -> tuple[bool, str]:
        query = DELETE_FIELD if name == "field" else ""
        with self.captureOnCommitCallbacks(execute=True):
            return delete(user or self.owner, self.rows[name], query)

    def hold(self, document, *permissions):
        return barriers.hold(
            "Litigation hold",
            objects=[document],
            permissions=permissions or ["documents.remove_document"],
        )

    def exists(self, name) -> bool:
        row = self.rows[name]
        return type(row).objects.filter(pk=row.pk).exists()

    def about_the_document(self) -> dict[str, int]:
        return {
            model.__name__: model.objects.filter(document=self.document).count()
            for model in (
                AgentActionResult,
                Annotation,
                CorpusActionExecution,
                Datacell,
                DocumentAnalysisRow,
                DocumentPath,
                DocumentSummaryRevision,
                Relationship,
            )
        }


@enforced
class DeletionUnderAHoldTests(HeldRecordsTests):
    def test_nothing_goes_that_is_about_a_held_document(self):
        before = self.about_the_document()
        self.assertTrue(all(before.values()), before)
        hold = self.hold(self.document)
        # Directly deleting one of them is refused as well.
        self.assertFalse(self.annotation.user_can(self.owner, P.DELETE))
        for name in self.rows:
            with self.subTest(name):
                ok, message = self.attempt(name)
                self.assertFalse(ok)
                self.assertIn("have to be kept", message)
                self.assertTrue(self.exists(name))
        self.assertEqual(self.about_the_document(), before)
        self.assertEqual(DocumentRelationship.objects.count(), 1)

        hold.delete()
        for name in self.rows:
            with self.subTest(name, hold="lifted"):
                self.assertEqual(self.attempt(name), (True, self.attempt_message(name)))
                self.assertFalse(self.exists(name))

    def attempt_message(self, name):
        return {
            "analysis": "SUCCESS",
            "column": "STARTED!",
            "field": "Metadata field deleted successfully",
        }.get(name, "Success!")

    def test_a_document_that_the_delete_does_not_reach_is_no_obstacle(self):
        self.hold(self.other_document)
        for name in self.rows:
            with self.subTest(name):
                self.assertTrue(self.attempt(name)[0])

    def test_a_hold_that_allows_deleting_is_no_obstacle(self):
        self.hold(self.document, "documents.update_document")
        self.assertTrue(self.attempt("analysis")[0])

    def test_a_link_from_a_held_document_keeps_the_corpus(self):
        """The corpus of a document in its trash knows about it, too."""
        self.matter.remove_document(document=self.sibling, user=self.owner)
        hold = self.hold(self.sibling)
        self.assertFalse(self.attempt("corpus")[0])
        hold.delete()
        self.assertTrue(self.attempt("corpus")[0])

    def test_a_held_corpus_keeps_the_annotations_of_a_run(self):
        """A person cannot delete them one by one either."""
        barriers.hold(
            "Hold", objects=[self.matter], permissions=["corpuses.remove_corpus"]
        )
        self.assertFalse(self.annotation.user_can(self.owner, P.DELETE))
        self.assertFalse(self.attempt("analysis")[0])
        # The values of an extract are about their document alone.
        self.assertTrue(self.attempt("extract")[0])

    def test_a_run_that_has_no_results_yet_is_about_its_documents_too(self):
        extract, analysis = self.rows["extract"], self.rows["analysis"]
        Datacell.objects.filter(extract=extract).delete()
        empty = Analysis.objects.create(
            analyzer=analysis.analyzer, analyzed_corpus=self.matter, creator=self.owner
        )
        extract.documents.set([self.document])
        empty.analyzed_documents.set([self.document])
        hold = self.hold(self.document)
        for row in (extract, empty):
            self.assertFalse(delete(self.owner, row)[0])
        hold.delete()
        for row in (extract, empty):
            with self.captureOnCommitCallbacks(execute=True):
                self.assertTrue(delete(self.owner, row)[0])

    def test_a_hold_can_name_the_values_themselves(self):
        self.hold(self.document, "extracts.remove_datacell")
        for name in ("extract", "column", "field"):
            with self.subTest(name):
                self.assertFalse(self.attempt(name)[0])
        self.assertTrue(self.attempt("analysis")[0])

    def test_citing_a_held_document_does_not_keep_anything(self):
        """The citation is about the text that cites, and goes with that text."""
        citation = CorpusReference(
            corpus=self.matter,
            reference_type="LAW",
            source_annotation=self.annotation,
            target_document=self.other_document,
            target_corpus=self.other_matter,
            creator=self.owner,
        )
        CorpusReference.objects.bulk_create([citation])  # Its label does not matter.
        self.hold(self.other_document)
        barriers.restrict("Elsewhere", objects=[self.other_matter])
        self.assertTrue(self.attempt("corpus")[0])
        self.assertFalse(CorpusReference.objects.exists())

    def test_a_document_stays_while_it_is_linked_to_a_held_one(self):
        """Purging it would delete the relationship, which nobody may do directly."""
        link = DocumentRelationship.objects.get()
        self.assertEqual(link.source_document, self.sibling)
        hold = self.hold(self.document)
        self.matter.remove_document(document=self.sibling, user=self.owner)

        def purge() -> bool:
            return DocumentLifecycleService.permanently_delete_document(
                self.owner, self.sibling, self.matter
            )[0]

        self.assertFalse(purge())
        self.assertEqual(
            DocumentLifecycleService.empty_trash(self.owner, self.matter)[0], 0
        )
        self.assertTrue(DocumentRelationship.objects.filter(pk=link.pk).exists())
        # The same for one that is in no corpus.
        DocumentPath.objects.filter(document=self.sibling).delete()
        self.assertEqual(
            DocumentService.delete_documents(self.owner, [self.sibling.pk]), 0
        )
        hold.delete()
        self.assertEqual(
            DocumentService.delete_documents(self.owner, [self.sibling.pk]), 1
        )
        self.assertFalse(DocumentRelationship.objects.exists())

    def test_a_screen_around_one_document_stops_the_people_on_it(self):
        set_permissions_for_obj_to_user(self.colleague, self.rows["extract"], [P.CRUD])
        barriers.screen("Memo", objects=[self.document], parties=[self.colleague])
        self.assertFalse(self.attempt("extract", self.colleague)[0])
        self.assertFalse(self.attempt("corpus", self.colleague)[0])
        self.assertTrue(self.attempt("extract")[0])

    def test_the_shared_memory_of_a_corpus_can_be_on_hold(self):
        memory = Document.objects.create(title="Memory", creator=self.owner)
        Corpus.objects.filter(pk=self.matter.pk).update(memory_document=memory)
        hold = self.hold(memory)
        ok, message = self.attempt("corpus")
        self.assertFalse(ok)
        self.assertIn("memory", message)
        hold.delete()
        self.assertTrue(self.attempt("corpus")[0])
        self.assertFalse(Document.objects.filter(pk=memory.pk).exists())

    def test_a_held_document_keeps_its_metadata_and_summary(self):
        """What a corpus records about a document is held with it."""
        metadata = """
            mutation ($document: ID!, $corpus: ID!, $column: ID!, $value: GenericScalar!) {
                setMetadataValue(
                    documentId: $document, corpusId: $corpus,
                    columnId: $column, value: $value
                ) { ok }
                deleteMetadataValue(
                    documentId: $document, corpusId: $corpus, columnId: $column
                ) { ok }
            }
        """
        summary = """
            mutation ($document: ID!, $corpus: ID!) {
                updateDocumentSummary(
                    documentId: $document, corpusId: $corpus, newContent: "New"
                ) { ok }
            }
        """
        ids = {
            "document": to_global_id("DocumentType", self.document.pk),
            "corpus": to_global_id("CorpusType", self.matter.pk),
        }

        def attempts():
            values = execute_as(
                self.owner,
                metadata,
                column=to_global_id("ColumnType", self.column.pk),
                value="Beta",
                **ids,
            )
            values.update(execute_as(self.owner, summary, **ids))
            return {name: result["ok"] for name, result in values.items()}

        frozen = ["documents.update_document", "documents.remove_document"]
        hold = self.hold(self.document, *frozen)
        self.assertEqual(set(attempts().values()), {False})
        hold.delete()
        self.assertEqual(set(attempts().values()), {True})


class DeletionReachTests(HeldRecordsTests):
    def test_the_rule_follows_what_the_database_deletes(self):
        """Each field that names a document or corpus is known, for every row that goes."""
        pointers = {
            (CorpusReference, "target_document"),
            (CorpusReference, "target_corpus"),
        }
        for name, row in self.rows.items():
            known = {
                (child, field)
                for child, lookup, matters in cascade_of(row._meta.label)
                for field in (lookup, *(field for field, _matter in matters))
            }
            collector = Collector(using="default", origin=row)
            collector.collect([row])
            deleted = {
                *collector.data,
                *(rows.model for rows in collector.fast_deletes),
            } - {type(row)}
            named = {
                (child, field.name)
                for child in deleted
                for field in child._meta.concrete_fields
                if field.related_model in (Document, Corpus)
            }
            with self.subTest(name):
                self.assertTrue(named)
                self.assertEqual(named - known - pointers, set())

    def test_it_costs_nothing_while_walls_are_off(self):
        self.hold(self.document)
        with self.assertNumQueries(0):
            for row in self.rows.values():
                self.assertEqual(BaseService.require_deletable(row, self.owner), "")
        for name in self.rows:
            with self.subTest(name):
                self.assertTrue(self.attempt(name)[0])

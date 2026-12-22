"""What analyses and extractions may run on, and who gets what they produce."""

import importlib

from django.apps import apps
from django.core.files.base import ContentFile
from django.db import connection
from django.test import TestCase

from oc_extract.models import GroundedSpan
from opencontractserver.analyzer.models import Analyzer
from opencontractserver.annotations.models import SPAN_LABEL, Annotation
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.tests.helpers import execute_as
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.celery_tasks import get_extract_task_by_name
from opencontractserver.utils.extraction_grounding import persist_grounded_spans
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

TEXT = "Governed by the laws of New York."
EXTRACT_TASK = "opencontractserver.tasks.data_extract_tasks.doc_extract_query_task"
OTHER_TASK = "opencontractserver.tasks.doc_tasks.set_doc_lock_state"

CREATE_COLUMN = """
    mutation ($fieldset: ID!, $task: String) {
        createColumn(
            fieldsetId: $fieldset, name: "Law", query: "Which law?",
            outputType: "str", taskName: $task
        ) { ok message }
    }
"""
UPDATE_COLUMN = """
    mutation ($column: ID!, $task: String) {
        updateColumn(id: $column, taskName: $task) { ok message }
    }
"""


class RunCase(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="owner")
        self.reader = User.objects.create_user(username="reader")
        self.corpus = Corpus.objects.create(title="Deals", creator=self.owner)
        self.document = self.corpus.add_document(
            document=self.text_document("Lease"), user=self.owner
        )[0]
        set_permissions_for_obj_to_user(self.reader, self.corpus, [P.READ])
        self.analyzer = Analyzer.objects.create(
            id="labels", description="", task_name="tasks.label", creator=self.owner
        )

    def text_document(self, title):
        return Document.objects.create(
            title=title,
            creator=self.owner,
            file_type="text/plain",
            txt_extract_file=ContentFile(TEXT.encode(), name=f"{title}.txt"),
        )


class ExtractTaskTests(RunCase):
    def test_only_extract_tasks_are_found(self):
        self.assertIsNotNone(get_extract_task_by_name(EXTRACT_TASK))
        for name in (OTHER_TASK, "missing", "", None):
            self.assertIsNone(get_extract_task_by_name(name))

    def test_a_column_takes_only_an_extract_task(self):
        fieldset = Fieldset.objects.create(name="Terms", creator=self.owner)
        target = to_global_id("FieldsetType", fieldset.pk)
        self.assertTrue(
            execute_as(self.owner, CREATE_COLUMN, fieldset=target, task=EXTRACT_TASK)[
                "createColumn"
            ]["ok"]
        )
        with self.assertRaisesMessage(AssertionError, "registered extract tasks"):
            execute_as(self.owner, CREATE_COLUMN, fieldset=target, task=OTHER_TASK)
        column = fieldset.columns.get()
        for task, accepted in ((OTHER_TASK, False), (EXTRACT_TASK, True)):
            with self.subTest(task=task):
                updated = execute_as(
                    self.owner,
                    UPDATE_COLUMN,
                    column=to_global_id("ColumnType", column.pk),
                    task=task,
                )["updateColumn"]
                self.assertEqual(updated["ok"], accepted)
                column.refresh_from_db()
                self.assertEqual(column.task_name, EXTRACT_TASK)


class EvidenceTests(RunCase):
    """The passages an extract cites are as private as the extract."""

    def cite(self, user):
        fieldset = Fieldset.objects.create(name="Terms", creator=user)
        extract = Extract.objects.create(
            name="Law", corpus=self.corpus, fieldset=fieldset, creator=user
        )
        cell = Datacell.objects.create(
            extract=extract,
            column=Column.objects.create(
                fieldset=fieldset, name="Law", output_type="str", creator=user
            ),
            document=self.document,
            creator=user,
        )
        start = TEXT.index("New York")
        span = GroundedSpan(
            query_text="New York",
            matched_text="New York",
            char_start=start,
            char_end=start + len("New York"),
            match_type="exact",
            match_quality=1.0,
        )
        return cell, persist_grounded_spans(cell, self.corpus, [span], SPAN_LABEL)[0]

    def test_evidence_follows_its_extract(self):
        cell, evidence = self.cite(self.owner)
        self.assertEqual(evidence.created_by_extract, cell.extract)
        self.assertFalse(evidence.user_can(self.reader, P.READ))
        set_permissions_for_obj_to_user(self.reader, cell.extract, [P.READ])
        evidence = Annotation.objects.get(pk=evidence.pk)
        self.assertTrue(evidence.user_can(self.reader, P.READ))
        cell.extract.delete()
        self.assertFalse(Annotation.objects.filter(pk=evidence.pk).exists())

    def test_each_extract_has_its_own_evidence(self):
        cell, first = self.cite(self.owner)
        _, second = self.cite(self.owner)
        self.assertNotEqual(first, second)
        cell.extract.delete()
        self.assertTrue(Annotation.objects.filter(pk=second.pk).exists())

    def test_existing_evidence_is_attributed_when_one_extract_cites_it(self):
        (cell, single), (other_cell, _), (_, shared) = (
            self.cite(self.owner) for _ in range(3)
        )
        cell.sources.add(shared)
        other_cell.sources.set([shared])
        own = {row: row.created_by_extract for row in (single, shared)}
        Annotation.objects.filter(pk=shared.pk).update(created_by_extract=None)
        Annotation.objects.exclude(pk__in=[single.pk, shared.pk]).delete()
        Annotation.objects.filter(pk=single.pk).update(
            created_by_extract=None, raw_text="York"
        )
        with connection.schema_editor() as editor:
            importlib.import_module(
                "opencontractserver.annotations.migrations."
                "0107_grounding_annotation_source_extract"
            ).attribute_evidence(apps, editor)
        single.refresh_from_db()
        shared.refresh_from_db()
        self.assertEqual(single.created_by_extract, own[single])
        self.assertIsNone(shared.created_by_extract)

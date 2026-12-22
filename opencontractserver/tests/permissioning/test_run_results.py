"""What analyses and extractions may run on, and who gets what they produce."""

import importlib
from typing import Any
from unittest.mock import patch

from django.apps import apps
from django.core.files.base import ContentFile
from django.db import connection
from django.test import TestCase
from rest_framework.test import APIRequestFactory

from oc_extract.models import GroundedSpan
from opencontractserver.analyzer.models import Analysis, Analyzer, GremlinEngine
from opencontractserver.analyzer.views import AnalysisCallbackView
from opencontractserver.annotations.models import SPAN_LABEL, Annotation
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.shared.decorators import doc_analyzer_task
from opencontractserver.tests.helpers import execute_as
from opencontractserver.types.enums import JobStatus
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.analyzer import import_annotations_from_analysis
from opencontractserver.utils.celery_tasks import get_extract_task_by_name
from opencontractserver.utils.extraction_grounding import persist_grounded_spans
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

TEXT = "Governed by the laws of New York."
EXTRACT_TASK = "opencontractserver.tasks.data_extract_tasks.doc_extract_query_task"
OTHER_TASK = "opencontractserver.tasks.doc_tasks.set_doc_lock_state"

START = """
    mutation ($analyzer: ID!, $document: ID, $corpus: ID) {
        startAnalysisOnDoc(
            analyzerId: $analyzer, documentId: $document, corpusId: $corpus
        ) { ok message }
    }
"""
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


@doc_analyzer_task()
def label_every_document(*args, **kwargs):
    return ["Contract"], [], [], True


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


class StartAnalysisTests(RunCase):
    def start(self, user, **targets):
        kinds = {"document": "DocumentType", "corpus": "CorpusType"}
        with patch(
            "opencontractserver.tasks.corpus_tasks.process_analyzer",
            return_value=Analysis(pk=1),
        ) as run:
            data = execute_as(
                user,
                START,
                analyzer=to_global_id("AnalyzerType", self.analyzer.pk),
                **{k: to_global_id(kinds[k], v.pk) for k, v in targets.items()},
            )["startAnalysisOnDoc"]
        self.assertEqual(data["ok"], run.called)
        return data["ok"]

    def test_a_corpus_run_takes_update_on_the_corpus(self):
        document, corpus = self.document, self.corpus
        set_permissions_for_obj_to_user(self.reader, document, [P.READ])
        for targets in ({"corpus": corpus}, {"corpus": corpus, "document": document}):
            self.assertFalse(self.start(self.reader, **targets))
        set_permissions_for_obj_to_user(self.reader, corpus, [P.READ, P.UPDATE])
        for targets in ({"corpus": corpus}, {"corpus": corpus, "document": document}):
            self.assertTrue(self.start(self.reader, **targets))

    def test_the_document_must_be_in_the_corpus(self):
        elsewhere = self.text_document("Elsewhere")
        self.assertTrue(self.start(self.owner, document=elsewhere))
        self.assertFalse(self.start(self.owner, document=elsewhere, corpus=self.corpus))


class AnalyzerResultTests(RunCase):
    def labels_from_run(self, **scope):
        analysis = Analysis.objects.create(analyzer=self.analyzer, creator=self.reader)
        label_every_document.apply(  # type: ignore[attr-defined]
            kwargs={"doc_id": self.document.pk, "analysis_id": analysis.pk, **scope}
        ).get()
        return Annotation.objects.get(analysis=analysis)

    def test_results_outside_a_corpus_stay_with_the_analysis(self):
        self.document.is_public = True
        self.document.save()
        label = self.labels_from_run()
        self.assertEqual(label.created_by_analysis, label.analysis)
        self.assertTrue(label.user_can(self.reader, P.READ))
        self.assertFalse(label.user_can(self.owner, P.READ))

    def test_results_in_a_corpus_belong_to_it(self):
        label = self.labels_from_run(corpus_id=self.corpus.pk)
        self.assertEqual(label.corpus, self.corpus)
        self.assertIsNone(label.created_by_analysis)
        self.assertTrue(label.user_can(self.owner, P.READ))


class CallbackTests(RunCase):
    RESULTS = {
        "annotated_docs": {},
        "doc_labels": {},
        "text_labels": {},
        "label_set": {
            "id": "1",
            "title": "Results",
            "description": "",
            "icon_data": None,
            "icon_name": "",
            "creator": "analyzer",
        },
    }

    def setUp(self):
        super().setUp()
        Analyzer.objects.filter(pk=self.analyzer.pk).update(
            task_name=None,
            host_gremlin=GremlinEngine.objects.create(
                url="http://analyzer", creator=self.owner
            ),
        )
        self.analysis = Analysis.objects.create(
            analyzer_id=self.analyzer.pk,
            analyzed_corpus=self.corpus,
            creator=self.owner,
        )
        self.analysis.analyzed_documents.add(self.document)

    def report(self, token):
        request = APIRequestFactory().post(
            "/", self.RESULTS, format="json", HTTP_CALLBACK_TOKEN=token
        )
        with patch("opencontractserver.analyzer.views.import_analysis") as task:
            response = AnalysisCallbackView.as_view()(
                request, analysis_id=self.analysis.pk
            )
        return response.status_code, task.si.called

    def test_a_run_reports_once(self):
        token = self.analysis.rotate_callback_token()
        self.assertEqual(self.report(token), (200, True))
        self.assertEqual(self.report(token), (403, False))

    def test_a_failed_save_leaves_the_token_for_a_second_try(self):
        token = self.analysis.rotate_callback_token()
        with patch.object(Analysis, "save", side_effect=OSError("storage is down")):
            with self.assertRaises(OSError):
                self.report(token)
        self.assertEqual(self.report(token), (200, True))
        self.analysis.refresh_from_db()
        self.assertEqual(self.analysis.status, JobStatus.COMPLETED)

    def test_results_are_kept_for_submitted_documents_only(self):
        other = self.text_document("Unrelated")
        entry = {"doc_labels": ["1"], "labelled_text": []}
        label = {
            "id": "1",
            "color": "",
            "description": "",
            "icon": "",
            "text": "Contract",
            "label_type": "DOC_TYPE_LABEL",
        }
        results: Any = {
            **self.RESULTS,
            "doc_labels": {"1": label},
            "annotated_docs": {
                str(self.document.pk): entry,
                str(other.pk): entry,
                "x": entry,
            },
        }
        with patch(
            "opencontractserver.utils.analyzer.install_labels_for_analyzer",
            return_value={
                "1": self.corpus.ensure_label_and_labelset(
                    label_text="Contract",
                    creator_id=self.owner.pk,
                    label_type="DOC_TYPE_LABEL",
                ).pk
            },
        ):
            import_annotations_from_analysis(self.analysis.pk, self.owner.pk, results)
        self.assertEqual(
            [row.document for row in Annotation.objects.filter(analysis=self.analysis)],
            [self.document],
        )
        self.analysis.refresh_from_db()
        self.assertIn(f"skipped doc {other.pk}", self.analysis.import_log or "")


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

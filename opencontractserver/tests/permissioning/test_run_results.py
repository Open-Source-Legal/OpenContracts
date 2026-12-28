"""What analyses and extractions may run on, and who gets what they produce."""

import importlib
from typing import Any
from unittest.mock import patch

from django.apps import apps
from django.core.files.base import ContentFile
from django.db import connection
from django.db.models import UniqueConstraint
from django.test import TestCase
from rest_framework.test import APIRequestFactory

from oc_extract.models import GroundedSpan
from opencontractserver.analyzer.models import Analysis, Analyzer, GremlinEngine
from opencontractserver.analyzer.services import AnalysisLifecycleService
from opencontractserver.analyzer.views import AnalysisCallbackView
from opencontractserver.annotations.models import (
    SPAN_LABEL,
    Annotation,
    Relationship,
)
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
    CorpusActionTrigger,
)
from opencontractserver.corpuses.services.intelligence_setup import (
    CorpusIntelligenceSetupService,
)
from opencontractserver.documents.models import Document
from opencontractserver.enrichment.services import EnrichmentService
from opencontractserver.enrichment.services.authority_permissions import (
    LLM_TIER_DENIED,
)
from opencontractserver.enrichment.services.crawl_authorities_service import (
    CrawlAuthoritiesService,
)
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.llms.tools.core_tools.corpus_references import (
    discover_authorities,
)
from opencontractserver.llms.tools.core_tools.extracts_and_analyzers import (
    start_analysis,
)
from opencontractserver.shared.decorators import doc_analyzer_task
from opencontractserver.shared.services.authorization.corpus_actions import (
    triggered_actions,
)
from opencontractserver.tasks.corpus_tasks import process_corpus_action
from opencontractserver.tasks.extract_orchestrator_tasks import run_extract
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
SWITCH_ACTION = """
    mutation ($id: ID!, $disabled: Boolean) {
        updateCorpusAction(id: $id, disabled: $disabled) { ok message }
    }
"""
ITERATE = """
    mutation ($extract: ID!, $overrides: GenericScalar) {
        createExtractIteration(
            sourceExtractId: $extract, axis: "FIELDSET", columnOverrides: $overrides
        ) { ok message }
    }
"""


def migration(name):
    return importlib.import_module(f"opencontractserver.annotations.migrations.{name}")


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
        # Public, as the installation's own analyzers are.
        self.analyzer = Analyzer.objects.create(
            id="labels",
            description="",
            task_name="tasks.label",
            creator=self.owner,
            is_public=True,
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

    def test_the_analyzer_must_be_readable_and_switched_on(self):
        set_permissions_for_obj_to_user(self.reader, self.corpus, [P.READ, P.UPDATE])
        Analyzer.objects.filter(pk=self.analyzer.pk).update(is_public=False)
        self.assertFalse(self.start(self.reader, corpus=self.corpus))
        set_permissions_for_obj_to_user(self.reader, self.analyzer, [P.READ])
        self.assertTrue(self.start(self.reader, corpus=self.corpus))
        Analyzer.objects.filter(pk=self.analyzer.pk).update(disabled=True)
        for user in (self.reader, self.owner):
            self.assertFalse(self.start(user, corpus=self.corpus))

    def test_the_llm_tier_takes_an_authority_administrator_on_every_surface(self):
        analyzer = EnrichmentService.get_or_create_analyzer(self.owner.pk)
        admin = User.objects.create_superuser(username="librarian", password="x")
        set_permissions_for_obj_to_user(admin, self.corpus, [P.READ, P.UPDATE])
        options = {"use_llm": True, "corpus_id": 1, "doc_id": 2, "max_tokens": 5}

        def service(user):
            return AnalysisLifecycleService.start_document_analysis(
                user,
                analyzer_pk=analyzer.pk,
                corpus_pk=self.corpus.pk,
                analysis_input_data=options,
            ).ok

        def tool(user):
            return start_analysis(
                corpus_id=self.corpus.pk,
                analyzer_id=analyzer.pk,
                user_id=user.pk,
                analysis_input_data=options,
            )

        started = Analysis(pk=1, status=JobStatus.QUEUED.value)
        for name, start in {
            "opencontractserver.tasks.corpus_tasks": service,
            "opencontractserver.llms.tools.core_tools.extracts_and_analyzers": tool,
        }.items():
            with (
                self.subTest(surface=start.__name__),
                patch(f"{name}.process_analyzer", return_value=started) as run,
            ):
                if start is tool:
                    with self.assertRaisesMessage(ValueError, LLM_TIER_DENIED):
                        start(self.owner)
                else:
                    self.assertFalse(start(self.owner))
                run.assert_not_called()
                self.assertTrue(start(admin))
                # The run's own scope never comes from the caller's options.
                self.assertEqual(
                    run.call_args.kwargs["analysis_input_data"],
                    {"use_llm": True, "max_tokens": 5},
                )

        with self.assertRaisesMessage(ValueError, LLM_TIER_DENIED):
            discover_authorities(
                corpus_id=self.corpus.pk, creator_id=self.owner.pk, use_llm=True
            )

    def test_input_that_is_not_an_object_is_refused(self):
        # GraphQL's generic scalar lets any JSON value through.
        not_an_object: Any = ["use_llm"]
        result = AnalysisLifecycleService.start_document_analysis(
            self.owner,
            analyzer_pk=self.analyzer.pk,
            corpus_pk=self.corpus.pk,
            analysis_input_data=not_an_object,
        )
        self.assertFalse(result.ok)
        self.assertIn("must be an object", result.error)

    def test_an_action_on_a_disabled_analyzer_is_skipped_and_can_be_switched_off(self):
        action = CorpusAction.objects.create(
            name="Label",
            corpus=self.corpus,
            analyzer=self.analyzer,
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
            creator=self.owner,
        )

        def triggered():
            return list(triggered_actions(self.corpus.pk, action.trigger))

        def switch(**fields):
            action_id = to_global_id("CorpusActionType", action.pk)
            data = execute_as(self.owner, SWITCH_ACTION, id=action_id, **fields)
            return data["updateCorpusAction"]["ok"]

        self.assertEqual(triggered(), [action])
        Analyzer.objects.filter(pk=self.analyzer.pk).update(disabled=True)
        with self.assertLogs(
            "opencontractserver.shared.services.authorization.corpus_actions", "INFO"
        ) as logs:
            self.assertEqual(triggered(), [])
        self.assertIn(f"CorpusAction {action.pk} skipped", logs.output[0])

        self.assertTrue(switch(disabled=True))
        action.refresh_from_db()
        self.assertTrue(action.disabled)
        self.assertFalse(switch(disabled=False))
        Analyzer.objects.filter(pk=self.analyzer.pk).update(disabled=False)
        self.assertTrue(switch(disabled=False))
        self.assertEqual(triggered(), [action])

    def test_intelligence_setup_leaves_out_a_disabled_analyzer(self):
        analyzer = EnrichmentService.get_or_create_analyzer(self.owner.pk)
        for disabled in (False, True):
            with self.subTest(disabled=disabled):
                Analyzer.objects.filter(pk=analyzer.pk).update(disabled=disabled)
                status = CorpusIntelligenceSetupService.status(
                    self.owner, self.corpus.pk
                )
                assert status.value is not None
                self.assertIs(status.value.reference_available, not disabled)

    def test_the_migration_publishes_the_builtin_analyzers_only(self):
        own = Analyzer.objects.create(
            id="own", description="", task_name="tasks.own", creator=self.owner
        )
        Analyzer.objects.exclude(pk=own.pk).delete()
        builtin = [
            service.get_or_create_analyzer(self.owner.pk)
            for service in (EnrichmentService, CrawlAuthoritiesService)
        ]
        Analyzer.objects.update(is_public=False)
        importlib.import_module(
            "opencontractserver.analyzer.migrations"
            ".0024_publish_builtin_enrichment_analyzers"
        ).publish(apps, None)
        self.assertCountEqual(Analyzer.objects.filter(is_public=True), builtin)

    def test_a_builtin_analyzer_is_everyones_whoever_ran_it_first(self):
        Analyzer.objects.all().delete()
        for service in (EnrichmentService, CrawlAuthoritiesService):
            analyzer = service.get_or_create_analyzer(self.owner.pk)
            self.assertTrue(analyzer.user_can(self.reader, P.READ))

    def test_the_document_must_be_in_the_corpus(self):
        elsewhere = self.text_document("Elsewhere")
        self.assertTrue(self.start(self.owner, document=elsewhere))
        self.assertFalse(self.start(self.owner, document=elsewhere, corpus=self.corpus))


class AnalyzerResultTests(RunCase):
    def labels_from_run(self, **scope):
        analysis = Analysis.objects.create(
            analyzer=self.analyzer,
            creator=self.reader,
            analyzed_corpus_id=scope.get("corpus_id"),
        )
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
        set_permissions_for_obj_to_user(self.reader, self.corpus, [P.READ, P.UPDATE])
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

    def post(self, token, results=RESULTS):
        request = APIRequestFactory().post(
            "/", results, format="json", HTTP_CALLBACK_TOKEN=token
        )
        return AnalysisCallbackView.as_view()(request, analysis_id=self.analysis.pk)

    def report(self, token, results=RESULTS):
        with patch("opencontractserver.analyzer.views.import_analysis") as task:
            response = self.post(token, results)
        return response.status_code, task.si.called

    def test_a_run_reports_once(self):
        token = self.analysis.rotate_callback_token()
        self.assertEqual(self.report(token), (200, True))
        self.assertEqual(self.report(token), (403, False))

    def test_one_of_two_simultaneous_reports_redeems_the_token(self):
        token = self.analysis.rotate_callback_token()
        first, second = (Analysis.objects.get(pk=self.analysis.pk) for _ in range(2))
        self.assertFalse(first.redeem_callback_token("guess"))
        self.assertTrue(first.redeem_callback_token(token))
        self.assertFalse(second.redeem_callback_token(token))

    def test_a_failed_save_leaves_the_token_for_a_second_try(self):
        token = self.analysis.rotate_callback_token()
        with patch.object(Analysis, "save", side_effect=OSError("storage is down")):
            with self.assertRaises(OSError):
                self.report(token)
        self.assertEqual(self.report(token), (200, True))
        self.analysis.refresh_from_db()
        self.assertEqual(self.analysis.status, JobStatus.COMPLETED)

    def test_results_of_the_wrong_format_leave_the_token(self):
        token = self.analysis.rotate_callback_token()
        self.assertEqual(self.report(token, {"oops": 1}), (400, False))
        self.analysis.refresh_from_db()
        self.assertEqual(self.analysis.status, JobStatus.FAILED)
        self.assertEqual(self.report(token), (200, True))
        self.analysis.refresh_from_db()
        self.assertEqual(self.analysis.status, JobStatus.COMPLETED)

    def test_results_that_cannot_be_queued_leave_the_token(self):
        token = self.analysis.rotate_callback_token()
        with (
            patch(
                "celery.canvas.Signature.apply_async", side_effect=OSError("no broker")
            ),
            self.assertRaises(OSError),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.post(token)
        self.assertEqual(self.report(token), (200, True))

    def test_results_are_queued_once_they_are_committed(self):
        token = self.analysis.rotate_callback_token()
        with patch("celery.canvas.Signature.apply_async") as queue:
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.post(token).status_code, 200)
                queue.assert_not_called()
            queue.assert_called_once()

    def test_a_failed_import_changes_only_its_log(self):
        """The import may have read the analysis before the callback was saved."""
        token = self.analysis.rotate_callback_token()

        def finish_the_callback(**kwargs):
            self.report(token)
            raise ValueError("bad labels")

        with patch(
            "opencontractserver.utils.analyzer.install_labels_for_analyzer",
            side_effect=finish_the_callback,
        ):
            import_annotations_from_analysis(
                self.analysis.pk, self.owner.pk, self.RESULTS  # type: ignore[arg-type]
            )
        self.analysis.refresh_from_db()
        self.assertIn("bad labels", self.analysis.import_log or "")
        self.assertEqual(self.analysis.status, JobStatus.COMPLETED)
        self.assertEqual(self.report(token), (403, False))

    def test_annotations_that_cannot_be_imported_are_logged(self):
        entry = {"doc_labels": ["7"], "labelled_text": [{"annotationLabel": "8"}]}
        results: Any = {
            **self.RESULTS,
            "annotated_docs": {str(self.document.pk): entry},
        }
        Analysis.objects.filter(pk=self.analysis.pk).update(import_log="Started")
        with patch(
            "opencontractserver.utils.analyzer.install_labels_for_analyzer",
            return_value={},
        ):
            import_annotations_from_analysis(self.analysis.pk, self.owner.pk, results)
        self.analysis.refresh_from_db()
        started, document_label, span = (self.analysis.import_log or "").split("\n")
        self.assertEqual(started, "Started")
        self.assertIn("failed to import doc annotation 7", document_label)
        self.assertIn("failed to import span annotation", span)
        self.assertFalse(Annotation.objects.filter(analysis=self.analysis).exists())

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

    def extract_with_old_task(self):
        """An extract with a column from before its task was removed."""
        fieldset = Fieldset.objects.create(name="Terms", creator=self.owner)
        Column.objects.create(
            fieldset=fieldset,
            name="Law",
            query="Which law?",
            output_type="str",
            task_name=OTHER_TASK,
            creator=self.owner,
        )
        extract = Extract.objects.create(
            name="Law", corpus=self.corpus, fieldset=fieldset, creator=self.owner
        )
        extract.documents.add(self.document)
        return extract

    def test_a_column_can_keep_its_old_task_name(self):
        extract = self.extract_with_old_task()
        column = to_global_id("ColumnType", extract.fieldset.columns.get().pk)
        copy = Fieldset.objects.create(name="Copy", creator=self.owner)
        target = to_global_id("FieldsetType", copy.pk)
        source = to_global_id("ExtractType", extract.pk)
        for field, mutation, variables in (
            ("updateColumn", UPDATE_COLUMN, {"column": column, "task": OTHER_TASK}),
            ("createColumn", CREATE_COLUMN, {"fieldset": target, "task": OTHER_TASK}),
            ("createExtractIteration", ITERATE, {"extract": source}),
        ):
            with self.subTest(field):
                data = execute_as(self.owner, mutation, **variables)
                self.assertTrue(data[field]["ok"])
        self.assertEqual(Column.objects.filter(task_name=OTHER_TASK).count(), 3)

    def test_a_refused_iteration_leaves_no_fieldset(self):
        extract = self.extract_with_old_task()
        column = to_global_id("ColumnType", extract.fieldset.columns.get().pk)
        with self.assertRaisesMessage(AssertionError, "registered extract tasks"):
            execute_as(
                self.owner,
                ITERATE,
                extract=to_global_id("ExtractType", extract.pk),
                overrides={column: {"task_name": "missing"}},
            )
        self.assertEqual(Fieldset.objects.get(), extract.fieldset)

    def test_a_cell_without_a_task_fails_and_names_it(self):
        extract = self.extract_with_old_task()
        CorpusAction.objects.create(
            name="Extract",
            corpus=self.corpus,
            fieldset=extract.fieldset,
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
            creator=self.owner,
        )
        run_extract.apply(args=(extract.pk, self.owner.pk)).get()
        process_corpus_action.apply(
            args=(self.corpus.pk, [self.document.pk], self.owner.pk, "add_document")
        ).get()
        cells = Datacell.objects.all()
        self.assertEqual(len(cells), 2)
        for cell in cells:
            self.assertIsNotNone(cell.failed)
            self.assertIn(OTHER_TASK, cell.stacktrace or "")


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

    def test_existing_evidence_is_attributed_when_only_one_extract_uses_it(self):
        (cell, single), (other_cell, _), (_, shared), (_, linked) = (
            self.cite(self.owner) for _ in range(4)
        )
        cell.sources.add(shared)
        other_cell.sources.set([shared])
        Relationship.objects.create(
            document=self.document, corpus=self.corpus, creator=self.reader
        ).source_annotations.add(linked)
        rows = Annotation.objects.filter(pk__in=[single.pk, shared.pk, linked.pk])
        Annotation.objects.exclude(pk__in=rows).delete()
        for row in rows:  # Without an extract, only the text tells them apart.
            rows.filter(pk=row.pk).update(created_by_extract=None, raw_text=row.pk)
        with connection.schema_editor() as editor:
            migration("0107_grounding_annotation_source_extract").attribute_evidence(
                apps, editor
            )
        self.assertEqual(
            dict(rows.values_list("pk", "created_by_extract")),
            {single.pk: cell.extract_id, shared.pk: None, linked.pk: None},
        )

    def test_the_uniqueness_rule_can_change_in_both_directions(self):
        module = migration("0108_evidence_unique_per_extract")
        per_extract = next(
            constraint
            for constraint in Annotation._meta.constraints
            if constraint.name == "annotation_unique_span_label_evidence_key"
        )
        per_passage = UniqueConstraint(
            fields=module.key("SPAN"), condition=module.evidence("SPAN"), name="old"
        )
        cell, first = self.cite(self.owner)
        other_cell, second = self.cite(self.owner)
        rows = Annotation.objects.filter(pk__in=[first.pk, second.pk])
        with connection.schema_editor() as editor:
            editor.remove_constraint(Annotation, per_extract)
            for unflag, constraint, values in (
                (module.unflag_duplicates(), per_passage, {}),
                # What two deleted corpuses can leave behind.
                (
                    module.unflag_duplicates("created_by_extract"),
                    per_extract,
                    {"corpus": None, "created_by_extract": None},
                ),
            ):
                with self.subTest(constraint.name):
                    rows.update(is_grounding_source=True, **values)
                    unflag(apps, editor)
                    connection.check_constraints()
                    editor.add_constraint(Annotation, constraint)
                    self.assertEqual(rows.get(is_grounding_source=True), first)
                    editor.remove_constraint(Annotation, constraint)
        self.assertEqual(cell.sources.get(), first)
        self.assertEqual(other_cell.sources.get(), second)

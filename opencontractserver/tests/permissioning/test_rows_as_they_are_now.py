"""A change saves what it is about, and leaves the rest of the row as it is by then.

Requests and jobs read a row, work for a while and save it. Somebody else can close the
matter in between, which changes the public flag of everything in it.
"""

import io
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from typing import Any
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser
from django.db import OperationalError, connection, transaction
from django.test import TransactionTestCase
from rest_framework.test import APIRequestFactory

from config.graphql import extract_mutations
from config.graphql.core import mutations
from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.analyzer.views import AnalysisCallbackView
from opencontractserver.annotations.models import Annotation
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
    CorpusActionTrigger,
)
from opencontractserver.corpuses.services import CorpusService
from opencontractserver.corpuses.services.data_story import (
    get_or_create_default_profile_fieldset,
)
from opencontractserver.corpuses.services.visibility import CorpusVisibilityService
from opencontractserver.documents.models import Document
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.extracts.services import extract_service
from opencontractserver.pipeline.base.parser import BaseParser
from opencontractserver.pipeline.base.thumbnailer import BaseThumbnailGenerator
from opencontractserver.shared.decorators import corpus_analyzer_task
from opencontractserver.tasks.analyzer_tasks import mark_analysis_complete
from opencontractserver.tasks.corpus_tasks import process_corpus_action
from opencontractserver.tasks.export_tasks import finalize_export
from opencontractserver.tasks.extract_orchestrator_tasks import (
    mark_extract_complete,
    run_extract,
)
from opencontractserver.tests.helpers import (
    execute_as,
    run_while_uncommitted,
    wait_for_a_blocked_query,
)
from opencontractserver.tests.permissioning.test_private_names import NamesTestCase
from opencontractserver.types.enums import JobStatus
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User, UserExport
from opencontractserver.users.services.exports import UserExportService
from opencontractserver.utils.cleanup import delete_analysis_and_annotations
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)
from opencontractserver.utils.sharing import make_analysis_public


class OtherChangesTests(NamesTestCase):
    def setUp(self):
        super().setUp()
        schema = Fieldset.objects.create(name="Schema", creator=self.owner)
        self.extract = Extract.objects.create(
            name="Run", corpus=self.corpus, fieldset=schema, creator=self.owner
        )
        analyzer = Analyzer.objects.create(
            id="tasks.summary", task_name="tasks.summary", creator=self.owner
        )
        self.analysis = Analysis.objects.create(
            analyzer=analyzer, analyzed_corpus=self.corpus, creator=self.owner
        )
        for row in (self.document, self.extract, self.analysis):
            type(row).objects.filter(pk=row.pk).update(is_public=True)
        Document.objects.filter(pk=self.document.pk).update(backend_lock=False)

    @contextmanager
    def closed_after(self, model, name):
        """Somebody else closes the rows right after ``model.name`` was called."""
        call = getattr(model, name)

        def then_close(*args, **kwargs):
            result = call(*args, **kwargs)
            self.close()
            return result

        with patch.object(model, name, then_close):
            yield

    def close(self, *args, **kwargs):
        for row in (self.document, self.extract, self.analysis):
            type(row).objects.filter(pk=row.pk).update(is_public=False)
        Corpus.objects.filter(pk=self.corpus.pk).update(is_public=False)

    def assert_closed(self, row):
        row = type(row)._base_manager.get(pk=row.pk)
        self.assertFalse(row.is_public)
        self.assertFalse(row.user_can(AnonymousUser(), P.READ))
        return row

    def test_renaming_a_document(self):
        grant(self.colleague, self.document, [P.READ, P.UPDATE])
        query = """mutation ($id: String!) {
            updateDocument(id: $id, title: "New") { ok message } }"""
        with self.closed_after(mutations.BaseService, "get_or_none"):
            done = execute_as(self.colleague, query, id=self.gid(self.document))
        self.assertTrue(done["updateDocument"]["ok"], done)
        self.assertEqual(self.assert_closed(self.document).title, "New")

    def test_a_lock_that_came_meanwhile_counts(self):
        """The check is about the row that is saved, and not the one that was found."""
        grant(self.colleague, self.document, [P.READ, P.UPDATE])
        find = mutations.BaseService.get_or_none

        def find_then_lock(*args, **kwargs):
            row = find(*args, **kwargs)
            Document.objects.filter(pk=self.document.pk).update(user_lock=self.owner)
            return row

        with patch.object(mutations.BaseService, "get_or_none", find_then_lock):
            done = execute_as(
                self.colleague,
                """mutation ($id: String!) {
                    updateDocument(id: $id, title: "New") { ok } }""",
                id=self.gid(self.document),
            )
        self.assertFalse(done["updateDocument"]["ok"])
        self.document.refresh_from_db()
        self.assertEqual(self.document.title, "Lease")

    def test_renaming_and_starting_an_extract(self):
        calls = {
            "updateExtract": 'updateExtract(id: $id, title: "New") { ok message }',
            "startExtract": "startExtract(extractId: $id) { ok message }",
        }
        for name, call in calls.items():
            Extract.objects.filter(pk=self.extract.pk).update(is_public=True)
            finder = (
                (extract_service, "one_of")
                if name == "updateExtract"
                else (extract_service.ExtractService, "startable")
            )
            with (
                self.subTest(name),
                self.closed_after(*finder),
                patch.object(extract_mutations.run_extract, "s"),
            ):
                done = execute_as(
                    self.owner,
                    f"mutation ($id: ID!) {{ {call} }}",
                    id=self.gid(self.extract),
                )
                self.assertTrue(done[name]["ok"], done)
                self.assert_closed(self.extract)
        self.extract.refresh_from_db()
        self.assertEqual(self.extract.name, "New")
        self.assertIsNotNone(self.extract.started)

    def test_an_extract_that_runs(self):
        with self.closed_after(Extract.objects, "get"):
            mark_extract_complete(self.extract.pk)
        self.assertIsNotNone(self.assert_closed(self.extract).finished)

        Extract.objects.filter(pk=self.extract.pk).update(is_public=True)
        with self.closed_after(Extract.objects, "get"):
            run_extract.run(self.extract.pk, self.owner.pk)
        self.assertIsNotNone(self.assert_closed(self.extract).started)

    def test_an_analyzer_that_runs(self):
        def succeed(**kwargs):
            self.close()
            return {"found": 1}

        def fail(**kwargs):
            self.close()
            raise ValueError("no")

        for work, status in ((succeed, JobStatus.COMPLETED), (fail, JobStatus.FAILED)):
            with self.subTest(status=status):
                Analysis.objects.filter(pk=self.analysis.pk).update(is_public=True)
                work.__name__ = f"{status.value.lower()}_task"
                task = corpus_analyzer_task()(work)
                try:
                    task(analysis_id=self.analysis.pk, corpus_id=self.corpus.pk)
                except ValueError:
                    self.assertIs(status, JobStatus.FAILED)
                stored = self.assert_closed(self.analysis)
                self.assertEqual(stored.status, status.value)
                self.assertIsNotNone(stored.analysis_completed)

    def test_the_end_of_an_analysis(self):
        with self.closed_after(Analysis.objects, "get"):
            mark_analysis_complete(self.analysis.pk)
        stored = self.assert_closed(self.analysis)
        self.assertEqual(stored.status, JobStatus.COMPLETED.value)

    def test_the_output_of_a_parser(self):
        class Parser(BaseParser):
            def _parse_document_impl(self, user_id, doc_id, **kwargs):
                raise NotImplementedError

        data: Any = {
            "title": "Lease",
            "content": "Rent is 10",
            "page_count": 1,
            "pawls_file_content": [
                {
                    "page": {"width": 10, "height": 10, "index": 0},
                    "tokens": [
                        {"x": 1, "y": 1, "width": 1, "height": 1, "text": "Rent"}
                    ],
                }
            ],
            "labelled_text": [
                {
                    "id": "1",
                    "annotationLabel": "Heading",
                    "rawText": "Rent",
                    "page": 0,
                    "annotation_json": {
                        "0": {
                            "bounds": {"top": 1, "bottom": 2, "left": 1, "right": 2},
                            "tokensJsons": [{"pageIndex": 0, "tokenIndex": 0}],
                            "rawText": "Rent",
                        }
                    },
                    "parent_id": None,
                    "annotation_type": "TOKEN_LABEL",
                    "structural": True,
                }
            ],
            "doc_labels": [],
        }
        with self.closed_after(Document.objects, "get"):
            Parser().save_parsed_data(
                self.owner.pk, self.document.pk, data, self.corpus.pk
            )
        stored = self.assert_closed(self.document)
        self.assertEqual(stored.page_count, 1)
        structure = stored.structural_annotation_set
        self.assertEqual(structure.structural_annotations.get().raw_text, "Rent")
        self.assertTrue(stored.txt_extract_file.name)
        self.assertTrue(stored.pawls_parse_file.name)

    def test_publishing_an_analysis(self):
        """It ends while its annotations are published, and then somebody closes it."""
        Analysis.objects.filter(pk=self.analysis.pk).update(is_public=False)

        def meanwhile(*args, **kwargs):
            Analysis.objects.filter(pk=self.analysis.pk).update(
                status=JobStatus.COMPLETED.value, result_message="Done"
            )
            self.close()

        with patch.object(type(Annotation.objects.all()), "bulk_update", meanwhile):
            self.assertTrue(make_analysis_public(self.analysis.pk)["ok"])
        stored = self.assert_closed(self.analysis)
        self.assertEqual(
            (stored.status, stored.result_message, stored.backend_lock),
            (JobStatus.COMPLETED.value, "Done", False),
        )

    def test_the_answer_of_an_external_analyzer(self):
        token = self.analysis.rotate_callback_token()
        results: dict[str, Any] = {
            "annotated_docs": {},
            "doc_labels": {},
            "text_labels": {},
            "label_set": {
                "id": "1",
                "title": "Found",
                "description": "",
                "icon_data": None,
                "icon_name": None,
                "creator": self.owner.username,
            },
        }
        for body, code, status in (
            ({"wrong": 1}, 400, JobStatus.FAILED),
            (results, 200, JobStatus.COMPLETED),
        ):
            Analysis.objects.filter(pk=self.analysis.pk).update(is_public=True)
            with (
                self.subTest(status=status),
                self.closed_after(Analysis, "verify_callback_token"),
                patch("opencontractserver.analyzer.views.import_analysis"),
            ):
                request = APIRequestFactory().post(
                    "/", body, format="json", HTTP_CALLBACK_TOKEN=token
                )
                answer = AnalysisCallbackView.as_view()(
                    request, analysis_id=self.analysis.pk
                )
                self.assertEqual(answer.status_code, code)
                stored = self.assert_closed(self.analysis)
                self.assertIsNotNone(stored.analysis_completed)
                self.assertEqual(stored.status, status.value)

    def test_an_analysis_that_could_not_be_deleted(self):
        with (
            self.closed_after(Analysis.objects, "get"),
            patch.object(Analysis, "delete", side_effect=ValueError),
        ):
            self.assertFalse(delete_analysis_and_annotations(self.analysis.pk))
        self.assert_closed(self.analysis)

    def test_an_extract_that_an_action_adds_to(self):
        action = CorpusAction.objects.create(
            name="Fields",
            corpus=self.corpus,
            fieldset=self.extract.fieldset,
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
            creator=self.owner,
        )
        Extract.objects.filter(pk=self.extract.pk).update(corpus_action=action)
        with self.closed_after(Extract.objects, "get_or_create"):
            process_corpus_action(
                corpus_id=self.corpus.pk,
                document_ids=[self.document.pk],
                user_id=self.owner.pk,
                trigger=CorpusActionTrigger.ADD_DOCUMENT,
            )
        stored = self.assert_closed(self.extract)
        self.assertIsNotNone(stored.started)
        self.assertIn(self.document, stored.documents.all())

    def test_the_file_of_an_export(self):
        export = UserExport.objects.create(
            name="Lease", creator=self.owner, is_public=True
        )
        find = UserExportService.get_for_processing

        def find_then_close(pk):
            row = find(pk)
            UserExport.objects.filter(pk=pk).update(is_public=False, name="New")
            return row

        with patch.object(UserExportService, "get_for_processing", find_then_close):
            finalize_export(export.pk, "a.zip", io.BytesIO(b"zip"), "Lease")
        export.refresh_from_db()
        self.assertEqual((export.is_public, export.name), (False, "New"))
        self.assertTrue(export.file.name)
        self.assertIsNotNone(export.finished)

    def test_a_thumbnail(self):
        class Thumbnails(BaseThumbnailGenerator):
            def _generate_thumbnail_impl(self, *args, **kwargs):
                return b"png", "png"

        with self.closed_after(Document.objects, "get"):
            Thumbnails().generate_thumbnail(self.document.pk)
        self.assertTrue(self.assert_closed(self.document).icon.name)

    def test_a_logo(self):
        """The corpus is read before the logo is drawn."""
        Corpus.objects.filter(pk=self.corpus.pk).update(is_public=True)
        stale = Corpus.objects.get(pk=self.corpus.pk)
        self.close()
        result = CorpusService.update_icon(
            self.owner, stale, image_bytes=b"png", extension="png"
        )
        self.assertTrue(result.ok, result.error)
        self.assertTrue(self.assert_closed(self.corpus).icon.name)
        self.assert_closed(self.document)


@skipUnless(connection.vendor == "postgresql", "SQLite has no row locks")
class TwoChangesOfAnExtractTests(TransactionTestCase):
    """The second one starts before the first is committed, and goes by its outcome."""

    def setUp(self):
        self.enterContext(patch("opencontractserver.documents.signals.chain"))
        self.owner, self.colleague = (
            User.objects.create_user(username=name) for name in ("owner", "colleague")
        )
        self.here, self.there = (
            Corpus.objects.create(title=title, creator=self.owner)
            for title in ("Here", "There")
        )
        self.fits_here, self.fits_there, self.fits_both = (
            Fieldset.objects.create(name="Schema", creator=self.owner, corpus=corpus)
            for corpus in (self.here, self.there, None)
        )
        self.extract = Extract.objects.create(
            name="Run",
            corpus=self.here,
            fieldset=self.fits_both,
            creator=self.owner,
        )
        self.rows = Extract.objects.filter(pk=self.extract.pk)
        self.document = self.here.add_document(
            document=Document.objects.create(title="Lease", creator=self.owner),
            user=self.owner,
        )[0]

    def execute(self, query, **variables) -> dict:
        ids = {
            name: to_global_id(f"{type(row).__name__}Type", row.pk)
            for name, row in variables.items()
        }
        extract = to_global_id("ExtractType", self.extract.pk)
        return execute_as(self.owner, query, id=extract, **ids)

    def update(self, fieldset=None) -> dict:
        names = {"fieldset": fieldset} if fieldset else {}
        return self.execute(
            """mutation ($id: ID!, $fieldset: ID) {
                updateExtract(id: $id, title: "New", fieldsetId: $fieldset) {
                    ok message } }""",
            **names,
        )["updateExtract"]

    def move(self):
        self.rows.update(corpus=self.there)

    def test_a_fieldset_goes_with_the_corpus_by_then(self):
        refused = run_while_uncommitted(self.move, lambda: self.update(self.fits_here))
        self.assertFalse(refused["ok"])
        self.extract.refresh_from_db()
        self.assertEqual(self.extract.corpus, self.there)
        self.assertEqual(self.extract.fieldset, self.fits_both)

        self.rows.update(corpus=self.here)
        done = run_while_uncommitted(self.move, lambda: self.update(self.fits_there))
        self.assertTrue(done["ok"], done)
        self.extract.refresh_from_db()
        self.assertEqual(self.extract.corpus, self.there)
        self.assertEqual(self.extract.fieldset, self.fits_there)

    def test_an_extract_that_is_out_of_reach_by_then(self):
        def hand_over():
            self.rows.update(creator=self.colleague)
            grant(self.owner, self.extract, [P.READ])

        handed_over = run_while_uncommitted(hand_over, self.update)
        self.assertEqual(self.rows.get().name, "Run")
        self.rows.update(creator=self.owner)
        deleted = run_while_uncommitted(self.rows.delete, self.update)
        missing = self.update()
        self.assertFalse(missing["ok"])
        self.assertEqual([handed_over, deleted], [missing, missing])

    def move_by_mutation(self) -> dict:
        return self.execute(
            """mutation ($id: ID!, $corpus: ID) {
                updateExtract(id: $id, corpusId: $corpus) { ok message } }""",
            corpus=self.there,
        )["updateExtract"]

    def add_document(self) -> dict:
        return self.execute(
            """mutation ($id: ID!, $document: ID!) {
                addDocsToExtract(extractId: $id, documentIds: [$document]) {
                    ok message } }""",
            document=self.document,
        )["addDocsToExtract"]

    def test_documents_that_are_added_while_it_moves(self):
        answer = run_while_uncommitted(self.move_by_mutation, self.add_document)
        self.assertIn("skipped 1", answer["message"])
        self.extract.refresh_from_db()
        self.assertEqual(self.extract.corpus, self.there)
        self.assertFalse(self.extract.documents.exists())

    def test_a_move_while_documents_are_added(self):
        answer = run_while_uncommitted(self.add_document, self.move_by_mutation)
        self.assertFalse(answer["ok"])
        self.assertIn("are not in that corpus", answer["message"])
        self.extract.refresh_from_db()
        self.assertEqual(self.extract.corpus, self.here)
        self.assertEqual(self.extract.documents.get(), self.document)

    def test_a_move_while_an_action_adds_documents(self):
        self.rows.update(corpus_action=self.an_action())
        answer = run_while_uncommitted(self.run_actions, self.move_by_mutation)
        self.assertFalse(answer["ok"])
        self.assertIn("are not in that corpus", answer["message"])
        self.assertEqual(self.rows.get().corpus, self.here)
        self.assertEqual(self.extract.documents.get(), self.document)

    def test_a_request_that_changes_the_corpus_and_sets_it_up(self):
        """Documents are added to the extract of the setup in between."""
        fieldset, _ = get_or_create_default_profile_fieldset(self.owner)
        self.rows.update(fieldset=fieldset, corpus_action=self.an_action(fieldset))
        service = extract_service.ExtractService
        go_on, adding = service.for_action, []

        def add():
            try:
                return self.add_document()
            finally:
                connection.close()

        def after_an_addition(*args):
            adding.append(pool.submit(add))
            wait_for_a_blocked_query()
            return go_on(*args)

        with (
            ThreadPoolExecutor(1) as pool,
            patch.object(run_extract, "delay") as run,
            patch.object(service, "for_action", after_an_addition),
        ):
            with transaction.atomic():  # ``ATOMIC_REQUESTS``
                done = execute_as(
                    self.owner,
                    """mutation ($id: String!, $corpus: ID!) {
                        updateCorpus(id: $id, title: "New") { ok }
                        setupCorpusIntelligence(corpusId: $corpus) { ok } }""",
                    id=to_global_id("CorpusType", self.here.pk),
                    corpus=to_global_id("CorpusType", self.here.pk),
                )
            self.assertTrue(adding[0].result(timeout=10)["ok"])
        self.assertEqual([each["ok"] for each in done.values()], [True, True])
        run.assert_called_once_with(self.extract.pk, self.owner.pk)
        self.assertIsNotNone(self.rows.get().started)
        self.assertEqual(self.extract.documents.get(), self.document)

    def test_one_that_gets_a_corpus_meanwhile(self):
        """It is locked with this one, which publishing waits for."""
        self.rows.update(corpus=None)
        found = Extract.objects.get(pk=self.extract.pk)
        self.move()
        with transaction.atomic():
            service = extract_service.ExtractService
            self.assertEqual(service._lock_with_corpus(found).corpus, self.there)
            with ThreadPoolExecutor(1) as pool:
                free = pool.submit(self.is_free, self.there).result(timeout=10)
        self.assertFalse(free)

    @staticmethod
    def is_free(corpus) -> bool:
        """Whether another connection can lock it."""
        rows = Corpus.objects.without_tree_fields().select_for_update(nowait=True)
        try:
            with transaction.atomic():
                return bool(rows.get(pk=corpus.pk))
        except OperationalError:
            return False
        finally:
            connection.close()

    def test_the_corpus_that_it_has_left_is_free(self):
        """Another one can be waiting for it, with the lock of the new corpus."""
        locked, done = Event(), Event()

        def change():
            try:
                with transaction.atomic():
                    service = extract_service.ExtractService
                    found = service.lock_editable(self.owner, self.extract.pk)
                    locked.set()
                    done.wait(10)
                    return found and found.corpus
            finally:
                connection.close()

        with ThreadPoolExecutor(1) as pool:
            with transaction.atomic():
                self.assertTrue(self.move_by_mutation()["ok"])
                changing = pool.submit(change)
                wait_for_a_blocked_query()
            self.assertTrue(locked.wait(10))
            try:
                self.assertTrue(self.is_free(self.here))
                self.assertFalse(self.is_free(self.there))
            finally:
                done.set()
            self.assertEqual(changing.result(timeout=10), self.there)

    def test_a_malformed_id_reads_like_any_other_that_is_not_there(self):
        answers = [
            execute_as(
                self.owner,
                """mutation ($id: ID!, $corpus: ID) {
                    updateExtract(id: $id, corpusId: $corpus) { ok message } }""",
                id=to_global_id("ExtractType", key),
                corpus=to_global_id("CorpusType", self.there.pk),
            )["updateExtract"]
            for key in ("not-a-number", self.extract.pk + 1000)
        ]
        self.assertFalse(answers[0]["ok"])
        self.assertEqual(*answers)

    def an_action(self, fieldset=None) -> CorpusAction:
        return CorpusAction.objects.create(
            name="Profile",
            corpus=self.here,
            fieldset=fieldset or self.fits_both,
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
            creator=self.owner,
        )

    def run_actions(self):
        with patch("opencontractserver.tasks.corpus_tasks.chord"):
            process_corpus_action(
                corpus_id=self.here.pk,
                document_ids=[self.document.pk],
                user_id=self.owner.pk,
                trigger=CorpusActionTrigger.ADD_DOCUMENT,
            )

    def test_an_action_does_not_follow_an_extract_that_moves(self):
        """It goes on with a new one for its corpus."""
        action = self.an_action()
        self.rows.update(corpus_action=action)
        run_while_uncommitted(self.move_by_mutation, self.run_actions)
        self.assertFalse(self.extract.documents.exists())
        other = Extract.objects.exclude(pk=self.extract.pk).get(corpus_action=action)
        self.assertEqual(other.corpus, self.here)
        self.assertEqual(other.documents.get(), self.document)

    def test_its_corpus_is_published_while_documents_are_added(self):
        """Publishing holds the corpus, its documents and the extract."""
        answer = run_while_uncommitted(
            lambda: CorpusVisibilityService.publish(self.here.pk, self.owner.pk),
            self.add_document,
        )
        self.assertTrue(answer["ok"], answer)
        self.extract.refresh_from_db()
        self.assertTrue(self.extract.is_public)
        self.assertEqual(self.extract.documents.get(), self.document)

    def test_its_corpus_is_published_after_documents_were_added(self):
        """The list refers to both of them, and is checked at the very end."""
        self.rows.update(corpus_action=self.an_action())
        for add in (self.add_document, self.run_actions):
            with self.subTest(add.__name__):
                self.extract.documents.clear()
                for row in (self.here, self.document, self.extract):
                    type(row).objects.filter(pk=row.pk).update(is_public=False)
                run_while_uncommitted(
                    add,
                    lambda: CorpusVisibilityService.publish(
                        self.here.pk, self.owner.pk
                    ),
                )
                self.assertEqual(self.extract.documents.get(), self.document)
                for row in (self.here, self.document, self.extract):
                    row.refresh_from_db()
                    self.assertTrue(row.is_public)

    def test_its_corpus_is_deleted_while_an_action_collects_cells(self):
        """The action saves the extract again before it is done."""
        action = self.an_action()
        self.rows.update(corpus_action=action)

        def delete():
            try:
                return CorpusService.delete_corpus(
                    self.owner, Corpus.objects.get(pk=self.here.pk)
                )
            finally:
                connection.close()

        with ThreadPoolExecutor(1) as pool:
            with transaction.atomic():
                extract, created = extract_service.ExtractService.for_action(
                    action, self.here, self.fits_both, self.owner.pk
                )
                deleted = pool.submit(delete)
                wait_for_a_blocked_query()
                extract.save()
            self.assertTrue(deleted.result(timeout=10).ok)
        self.assertEqual((extract.pk, created), (self.extract.pk, False))
        self.assertIsNone(self.rows.get().corpus_id)
        self.assertFalse(Corpus.objects.filter(pk=self.here.pk).exists())

    def test_its_corpus_is_published_during_a_change(self):
        """Publishing holds the corpus and its documents while it waits."""
        run_while_uncommitted(
            lambda: self.assertTrue(self.update(self.fits_here)["ok"]),
            lambda: CorpusVisibilityService.publish(self.here.pk, self.owner.pk),
        )
        for row in (self.here, self.document, self.extract):
            row.refresh_from_db()
            self.assertTrue(row.is_public)
        self.assertEqual(self.extract.name, "New")
        self.assertEqual(self.extract.fieldset, self.fits_here)

    def test_a_run_goes_on_during_a_change(self):
        """It writes cells, which refer to the extract."""
        column = Column.objects.create(
            name="Term", fieldset=self.fits_both, creator=self.owner, output_type="str"
        )

        def write_a_cell():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '2s'")
                return Datacell.objects.create(
                    extract=self.extract,
                    column=column,
                    document=self.document,
                    data_definition="Term",
                    creator=self.owner,
                )
            finally:
                connection.close()

        with ThreadPoolExecutor(1) as pool, transaction.atomic():
            service = extract_service.ExtractService
            self.assertIsNotNone(service.lock_editable(self.owner, self.extract.pk))
            cell = pool.submit(write_a_cell).result(timeout=10)
        self.assertEqual(cell.extract, self.extract)

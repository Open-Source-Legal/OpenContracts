"""
``bulkDocumentUploadStatus`` for imports that really ran.

Every test here uploads an archive through the REST endpoints the interface
uses and then asks for its status. None of them puts a result into the backend
by hand: that is how the status query was tested while it could not see any
import finish, because the task ran under another id than the job.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from celery.contrib.testing.worker import start_worker
from celery.result import denied_join_result
from celery.signals import before_task_publish, setup_logging, task_postrun
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, TransactionTestCase, override_settings
from rest_framework.test import APIClient

from config.celery_app import app as celery_app
from config.graphql.schema import schema
from config.graphql.testing import Client as GraphQLClient
from opencontractserver.constants.zip_import import (
    get_bulk_upload_owner_cache_ttl_seconds,
)
from opencontractserver.corpuses.models import Corpus, TemporaryFileHandle
from opencontractserver.document_imports.services import _queue_import
from opencontractserver.documents.models import Document
from opencontractserver.tasks.import_tasks import (
    import_corpus,
    import_zip_with_folder_structure,
    process_documents_zip,
)
from opencontractserver.tests.test_document_imports_rest import (
    PDF_BYTES,
    TXT_BYTES,
    ZIP_TO_CORPUS_URL,
    ZIP_URL,
    _make_zip,
)
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

User = get_user_model()

STATUS_QUERY = """
    query BulkDocumentUploadStatus($jobId: String!) {
        bulkDocumentUploadStatus(jobId: $jobId) {
            jobId
            completed
            success
            totalFiles
            processedFiles
            skippedFiles
            errorFiles
            documentIds
            errors
        }
    }
"""

# Two documents and a file that no parser accepts.
ARCHIVE = {
    "contracts/a.pdf": PDF_BYTES,
    "contracts/b.txt": TXT_BYTES,
    "contracts/c.bin": b"\x00\x01\x02\x03\xff\xfe",
}

WORKER_TIMEOUT_SECONDS = 60
POLL_SECONDS = 0.1


class ImportStatusTestCase(TransactionTestCase):
    """Uploads as the interface does, and asks as the interface does."""

    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user(
            username="import-owner", password="pw", is_usage_capped=False
        )
        self.stranger = User.objects.create_user(
            username="import-stranger", password="pw", is_usage_capped=False
        )
        self.corpus = Corpus.objects.create(
            title="Imported matters", creator=self.owner, backend_lock=False
        )
        set_permissions_for_obj_to_user(self.owner, self.corpus, [PermissionTypes.CRUD])
        # Leave nothing on the in-memory broker for, and take nothing from, the
        # rest of the suite.
        celery_app.control.purge()
        self.addCleanup(celery_app.control.purge)

    def _upload(self, url: str, corpus_field: str) -> str:
        client = APIClient()
        client.force_authenticate(user=self.owner)
        response = client.post(
            url,
            {
                "file": SimpleUploadedFile(
                    "bundle.zip", _make_zip(ARCHIVE), content_type="application/zip"
                ),
                corpus_field: str(self.corpus.pk),
                "make_public": "false",
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 202, response.content)
        return response.json()["job_id"]

    def upload_documents_zip(self) -> str:
        """The upload dialog. Returns the job id."""
        return self._upload(ZIP_URL, "add_to_corpus_id")

    def upload_zip_to_corpus(self) -> str:
        """The bulk import dialog, which keeps folders. Returns the job id."""
        return self._upload(ZIP_TO_CORPUS_URL, "corpus_id")

    def status(self, job_id: str, user=None) -> dict[str, Any]:
        response = GraphQLClient(
            schema, context_value=SimpleNamespace(user=user or self.owner)
        ).execute(STATUS_QUERY, variable_values={"jobId": job_id})
        self.assertIsNone(response.get("errors"))
        return response["data"]["bulkDocumentUploadStatus"]

    def assert_unfinished(self, status: dict[str, Any], job_id: str, why: str) -> None:
        self.assertEqual(
            status,
            {
                "jobId": job_id,
                "completed": False,
                "success": False,
                "totalFiles": None,
                "processedFiles": None,
                "skippedFiles": None,
                "errorFiles": None,
                "documentIds": None,
                "errors": [why],
            },
        )

    def assert_imported(self, status: dict[str, Any], job_id: str) -> None:
        document_ids = status.pop("documentIds")
        self.assertEqual(
            status,
            {
                "jobId": job_id,
                "completed": True,
                "success": True,
                "totalFiles": 3,
                "processedFiles": 2,
                "skippedFiles": 1,
                "errorFiles": 0,
                "errors": [],
            },
        )
        self.assertEqual(len(document_ids), 2)
        self.assertEqual(Document.objects.filter(pk__in=document_ids).count(), 2)


@override_settings(CELERY_TASK_ALWAYS_EAGER=False)
class ImportDispatchTests(ImportStatusTestCase, TestCase):
    """What is sent to the broker, and when. No worker runs."""

    def setUp(self):
        super().setUp()
        self.published: list[tuple[str, str]] = []
        before_task_publish.connect(self._record)
        self.addCleanup(before_task_publish.disconnect, self._record)

    def _record(self, sender=None, headers=None, **kwargs):
        self.published.append((sender, headers["id"]))

    def test_both_imports_are_sent_under_their_job_id_after_the_commit(self):
        for upload, task in (
            (self.upload_documents_zip, process_documents_zip),
            (self.upload_zip_to_corpus, import_zip_with_folder_structure),
        ):
            with self.subTest(task=task.name):
                self.published.clear()
                with self.captureOnCommitCallbacks() as callbacks:
                    job_id = upload()
                # The worker would not find the staged archive yet.
                self.assertEqual(self.published, [])

                for callback in callbacks:
                    callback()
                self.assertIn((task.name, job_id), self.published)

    def test_an_import_without_a_job_gets_an_id_from_celery(self):
        with self.captureOnCommitCallbacks(execute=True):
            _queue_import(import_corpus.s(0, self.owner.pk, None))
            _queue_import(import_corpus.s(0, self.owner.pk, None))

        ids = [task_id for _, task_id in self.published]
        self.assertEqual(len(ids), 2)
        self.assertEqual(len({uuid.UUID(task_id) for task_id in ids}), 2)

    def test_the_result_outlives_the_owner_entry(self):
        """Otherwise a finished import would turn back into a running one."""
        self.assertGreaterEqual(
            celery_app.backend.expires, get_bulk_upload_owner_cache_ttl_seconds()
        )


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class EagerImportStatusTests(ImportStatusTestCase, TestCase):
    """Tasks run inside the request: tests, and ``LITE_TASK_MODE=eager``."""

    def test_documents_zip_reports_its_result(self):
        job_id = self.upload_documents_zip()
        self.assert_imported(self.status(job_id), job_id)

    def test_zip_to_corpus_reports_its_result(self):
        job_id = self.upload_zip_to_corpus()
        self.assert_imported(self.status(job_id), job_id)

    def test_a_stranger_is_turned_away_before_the_result_is_looked_up(self):
        """The job id now opens a Celery result, so ownership has to come first."""
        job_id = self.upload_documents_zip()
        unknown_id = str(uuid.uuid4())
        not_found = "Bulk upload job not found."

        with patch.object(celery_app, "AsyncResult") as lookup:
            answer = self.status(job_id, user=self.stranger)
            answer_for_unknown = self.status(unknown_id, user=self.stranger)

        lookup.assert_not_called()
        self.assert_unfinished(answer, job_id, not_found)
        self.assert_unfinished(answer_for_unknown, unknown_id, not_found)


@override_settings(CELERY_TASK_ALWAYS_EAGER=False)
class WorkerImportStatusTests(ImportStatusTestCase):
    """A Celery worker takes the import off the broker, as in production."""

    def setUp(self):
        super().setUp()
        # Without a receiver the worker replaces the root logger's handlers.
        setup_logging.connect(self._keep_logging)
        self.addCleanup(setup_logging.disconnect, self._keep_logging)

    def _keep_logging(self, **kwargs):
        pass

    def run_worker_until(self, done: Callable[[], bool]) -> None:
        # A worker forbids its process to wait for results, and in the lite
        # profile that process is the web server too. ``start_worker`` lifts the
        # ban; put it back, so that the status is read under the same terms.
        with start_worker(celery_app, perform_ping_check=False), denied_join_result():
            deadline = time.monotonic() + WORKER_TIMEOUT_SECONDS
            while not done():
                if time.monotonic() > deadline:
                    self.fail("The worker did not get there in time.")
                time.sleep(POLL_SECONDS)

    def assert_runs_and_finishes(self, job_id: str) -> None:
        self.assert_unfinished(self.status(job_id), job_id, "Task is still running")
        # Polls the query, as the upload dialogs do.
        self.run_worker_until(lambda: self.status(job_id)["completed"])
        self.assert_imported(self.status(job_id), job_id)

    def test_documents_zip_is_running_and_then_finished(self):
        self.assert_runs_and_finishes(self.upload_documents_zip())

    def test_zip_to_corpus_is_running_and_then_finished(self):
        self.assert_runs_and_finishes(self.upload_zip_to_corpus())

    def test_a_second_delivery_does_not_replace_the_result(self):
        """A worker lost before its acknowledgement gets the import run again.

        The first run has removed the staged archive, so the second one fails.
        """
        job_id = self.upload_documents_zip()
        staged = TemporaryFileHandle.objects.get()
        process_documents_zip.apply_async(
            (staged.pk, self.owner.pk, job_id), task_id=job_id
        )
        runs: list[dict[str, Any]] = []

        def record(task_id=None, retval=None, **kwargs):
            if task_id == job_id:
                runs.append(retval)

        task_postrun.connect(record)
        self.addCleanup(task_postrun.disconnect, record)
        self.run_worker_until(lambda: len(runs) == 2)

        self.assertEqual([run["success"] for run in runs], [True, False])
        self.assert_imported(self.status(job_id), job_id)

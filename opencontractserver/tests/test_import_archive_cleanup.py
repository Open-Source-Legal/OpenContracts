"""An uploaded archive is gone, row and file, once its import has ended."""

import io
import json
import zipfile
from contextlib import nullcontext
from functools import partial
from typing import Any, ContextManager
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.db.models.signals import post_delete
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from opencontractserver.corpuses.models import Corpus, TemporaryFileHandle
from opencontractserver.documents.models import DocumentPath
from opencontractserver.lite.recovery import recover_interrupted_work
from opencontractserver.tasks.import_tasks import (
    import_corpus,
    import_zip_with_folder_structure,
    process_documents_zip,
)
from opencontractserver.tasks.import_tasks_v2 import import_corpus_v2
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

User = get_user_model()

TEXT = {"folder/agreement.txt": "This agreement is governed by the laws of Ohio."}
EMPTY_EXPORT = {
    "data.json": json.dumps(
        {
            "corpus": {
                "id": 1,
                "title": "Imported",
                "description": "",
                "icon_name": "",
                "icon_data": "",
                "creator": "someone@example.com",
                "label_set": "1",
            },
            "label_set": {
                "id": 1,
                "title": "Labels",
                "description": "",
                "icon_name": "",
                "icon_data": "",
                "creator": "someone@example.com",
            },
            "doc_labels": {},
            "text_labels": {},
            "annotated_docs": {},
        }
    )
}


def zipped(files: dict[str, str]) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return data.getvalue()


class ArchiveCleanupTests(TransactionTestCase):
    """Real commits, because the file goes when the deletion of its row commits."""

    def setUp(self):
        # Documents are processed by tasks of their own, which are not the subject.
        for target in (
            "opencontractserver.documents.signals.chain",
            "opencontractserver.documents.signals.calculate_embedding_for_doc_text",
        ):
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.user = User.objects.create_user("importer", is_usage_capped=False)
        self.corpus = Corpus.objects.create(title="Target", creator=self.user)

    def stage(self, content: bytes) -> TemporaryFileHandle:
        handle = TemporaryFileHandle.objects.create(
            file=ContentFile(content, name="upload.zip")
        )
        assert handle.file.name is not None
        self.addCleanup(default_storage.delete, handle.file.name)
        self.assertTrue(default_storage.exists(handle.file.name))
        return handle

    def assert_kept(self, handle):
        self.assertTrue(TemporaryFileHandle.objects.filter(pk=handle.pk).exists())
        self.assertTrue(default_storage.exists(handle.file.name))

    def assert_gone(self, handle):
        self.assertFalse(TemporaryFileHandle.objects.filter(pk=handle.pk).exists())
        self.assertFalse(default_storage.exists(handle.file.name))

    def imports(self):
        """The three kinds of import, each with an archive that it accepts."""
        common = {"user_id": self.user.pk, "job_id": "job"}
        corpus = {"corpus_id": self.corpus.pk}
        return {
            "documents": (partial(process_documents_zip, **common, **corpus), TEXT),
            "folders": (
                partial(import_zip_with_folder_structure, **common, **corpus),
                TEXT,
            ),
            "export": (
                partial(
                    import_corpus, user_id=self.user.pk, seed_corpus_id=self.corpus.pk
                ),
                EMPTY_EXPORT,
            ),
        }

    @staticmethod
    def succeeded(result) -> bool:
        return bool(result["success"] if isinstance(result, dict) else result)

    def test_after_a_successful_import(self):
        for kind, (run, files) in self.imports().items():
            with self.subTest(kind):
                handle = self.stage(zipped(files))
                result = run(temporary_file_handle_id=handle.pk)
                self.assertTrue(self.succeeded(result), result)
                self.assert_gone(handle)

    def test_after_an_import_that_failed(self):
        for kind, (run, _) in self.imports().items():
            with self.subTest(kind):
                handle = self.stage(b"PK\x03\x04 this is no archive")
                result = run(temporary_file_handle_id=handle.pk)
                self.assertFalse(self.succeeded(result), result)
                self.assert_gone(handle)

    def test_after_an_import_for_an_account_that_was_closed(self):
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        for kind, (run, files) in self.imports().items():
            with self.subTest(kind):
                handle = self.stage(zipped(files))
                self.assertFalse(
                    self.succeeded(run(temporary_file_handle_id=handle.pk))
                )
                self.assert_gone(handle)

    def test_after_an_import_that_was_refused(self):
        colleague = User.objects.create_user("colleague", is_usage_capped=False)
        hidden = Corpus.objects.create(title="Hidden", creator=colleague)
        shared = Corpus.objects.create(title="Shared", creator=colleague)
        set_permissions_for_obj_to_user(
            self.user, shared, [PermissionTypes.READ, PermissionTypes.UPDATE]
        )
        capped = User.objects.create_user("capped", is_usage_capped=True)
        capped_corpus = Corpus.objects.create(title="Capped", creator=capped)
        refusals: dict[str, tuple[dict[str, Any], ContextManager, str]] = {
            "publication": (
                {"corpus_id": shared.pk, "make_public": True},
                nullcontext(),
                "permission to publish",
            ),
            "quota": (
                {"user_id": capped.pk, "corpus_id": capped_corpus.pk},
                override_settings(USAGE_CAPPED_USER_DOC_CAP_COUNT=0),
                "maximum document limit",
            ),
            "corpus": ({"corpus_id": hidden.pk}, nullcontext(), "orpus"),
        }
        for kind, (run, files) in self.imports().items():
            if kind == "export":
                continue
            for reason, (arguments, refused, message) in refusals.items():
                with self.subTest(kind, reason=reason), refused:
                    handle = self.stage(zipped(files))
                    result = run(temporary_file_handle_id=handle.pk, **arguments)
                    self.assertFalse(result["success"])
                    self.assertIn(message, " ".join(result["errors"]))
                    self.assert_gone(handle)

    @override_settings(ZIP_MAX_FILE_COUNT=1)
    def test_after_an_archive_that_did_not_pass_validation(self):
        run, _ = self.imports()["folders"]
        handle = self.stage(zipped({"one.txt": "one", "two.txt": "two"}))
        result = run(temporary_file_handle_id=handle.pk)
        self.assertTrue(result["validation_errors"], result)
        self.assert_gone(handle)

    def test_a_stopped_worker_leaves_the_archive_for_the_next_one(self):
        """Celery stops a task with ``SystemExit`` and then delivers it again."""
        stopped_in = {
            "documents": "opencontractserver.tasks.import_tasks.is_plaintext_content",
            "folders": "opencontractserver.utils.zip_security.validate_zip_for_import",
            "export": "opencontractserver.tasks.import_tasks_v2._import_corpus",
        }
        for kind, (run, files) in self.imports().items():
            with self.subTest(kind):
                handle = self.stage(zipped(files))
                with patch(stopped_in[kind], side_effect=SystemExit):
                    with self.assertRaises(SystemExit):
                        run(temporary_file_handle_id=handle.pk)
                self.assert_kept(handle)

                result = run(temporary_file_handle_id=handle.pk)
                self.assertTrue(self.succeeded(result), result)
                self.assert_gone(handle)

    def test_celery_still_checks_the_arguments_of_a_call(self):
        for task in (
            process_documents_zip,
            import_zip_with_folder_structure,
            import_corpus_v2,
        ):
            with (
                self.subTest(task.name),
                self.assertRaisesMessage(TypeError, "missing"),
            ):
                task.__header__(1)

    def test_the_lite_profile_deletes_the_archives_of_imports_that_it_lost(self):
        handles = [self.stage(b"one"), self.stage(b"two")]
        recover_interrupted_work()
        for handle in handles:
            self.assert_gone(handle)

    def test_a_cleanup_that_fails_does_not_fail_the_import(self):
        run, files = self.imports()["documents"]
        broken = {
            "row": patch.object(TemporaryFileHandle, "delete", side_effect=OSError),
            "file": patch(
                "django.core.files.storage.FileSystemStorage.delete",
                side_effect=PermissionError,
            ),
        }
        for part, failure in broken.items():
            with self.subTest(part):
                handle = self.stage(zipped(files))
                with failure:
                    result = run(temporary_file_handle_id=handle.pk)
                self.assertTrue(result["success"], result)
                assert handle.file.name is not None
                self.assertTrue(default_storage.exists(handle.file.name))

    def test_a_deletion_that_is_rolled_back_keeps_the_file(self):
        handle = self.stage(b"content")
        pk = handle.pk
        with transaction.atomic():
            handle.delete()
            transaction.set_rollback(True)
        handle.pk = pk
        self.assert_kept(handle)

        TemporaryFileHandle.objects.get(pk=pk).delete()
        self.assert_gone(handle)

    def test_a_file_that_cannot_be_deleted_is_logged(self):
        handle = self.stage(b"content")
        with (
            patch(
                "django.core.files.storage.FileSystemStorage.delete",
                side_effect=PermissionError,
            ),
            self.assertLogs("opencontractserver.corpuses.models", "ERROR") as logs,
            transaction.atomic(),
        ):
            handle.delete()
        self.assertIn(handle.file.name, logs.output[0])
        self.assertFalse(TemporaryFileHandle.objects.exists())

    def test_a_handle_without_a_file_can_be_deleted(self):
        TemporaryFileHandle.objects.create().delete()
        self.assertFalse(TemporaryFileHandle.objects.exists())

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    def test_an_upload_leaves_nothing_behind(self):
        client = APIClient()
        client.force_authenticate(user=self.user)
        archives = []

        def remember(instance, **kwargs):
            name = instance.file.name
            self.assertTrue(default_storage.exists(name))
            archives.append(name)

        post_delete.connect(remember, sender=TemporaryFileHandle)
        self.addCleanup(post_delete.disconnect, remember, sender=TemporaryFileHandle)

        response = client.post(
            "/api/imports/zip-to-corpus/",
            {
                "file": SimpleUploadedFile("matter.zip", zipped(TEXT)),
                "corpus_id": str(self.corpus.pk),
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual(DocumentPath.objects.filter(corpus=self.corpus).count(), 1)
        self.assertEqual(len(archives), 1)
        self.assertFalse(default_storage.exists(archives[0]))
        self.assertFalse(TemporaryFileHandle.objects.exists())

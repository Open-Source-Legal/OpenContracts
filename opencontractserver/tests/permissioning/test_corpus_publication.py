"""Publishing a corpus, closing it again, and what moves along with it."""

from contextlib import nullcontext
from io import BytesIO, StringIO
from unittest.mock import patch
from zipfile import ZipFile

from django.contrib.auth.models import AnonymousUser
from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import (
    TOKEN_LABEL,
    Annotation,
    AnnotationLabel,
    LabelSet,
    Relationship,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import (
    CorpusService,
    CorpusVisibilityService,
    DocumentLifecycleService,
)
from opencontractserver.document_imports.services import (
    import_document_for_user,
    import_documents_zip_for_user,
    import_zip_to_corpus_for_user,
)
from opencontractserver.documents.models import Document, DocumentAnalysisRow
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.tasks.permissioning_tasks import make_corpus_public_task
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user
from opencontractserver.worker_uploads.models import CorpusAccessToken, WorkerAccount


class PublicationCase(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="owner")
        self.member = User.objects.create_user(username="member")
        self.corpus = Corpus.objects.create(title="Deals", creator=self.owner)

    def upload(self, text, path="/lease.txt", **kwargs):
        document, _, _ = self.corpus.import_content(
            content=text.encode(),
            user=self.owner,
            path=path,
            filename="lease.txt",
            file_type="text/plain",
            **kwargs,
        )
        return document

    def is_public(self, *rows):
        flags = []
        for row in rows:
            row.refresh_from_db()
            flags.append(row.is_public)
        return flags

    def set_public(self, value, user=None):
        """Change visibility and run the work that the request queued."""
        with self.captureOnCommitCallbacks(execute=True):
            return CorpusService.set_visibility(
                user or self.owner, Corpus.objects.get(pk=self.corpus.pk), value
            )


class ClosingCorpusTests(PublicationCase):
    def test_versions_and_trash_close_with_the_corpus(self):
        self.assertTrue(self.set_public(True).ok)
        self.corpus.refresh_from_db()
        first = self.upload("Rent is 10")
        second = self.upload("Rent is 12")
        self.assertEqual(self.is_public(first, second), [True, True])

        trashed = self.upload("Old terms", path="/old.txt")
        self.corpus.remove_document(document=trashed, user=self.owner)
        Document.objects.filter(pk=trashed.pk).update(is_public=True)  # legacy row

        self.assertTrue(self.set_public(False).ok)
        self.assertEqual(self.is_public(first, second, trashed), [False] * 3)

    def test_results_close_with_the_corpus(self):
        own = {"creator": self.owner}
        document = self.upload("Rent is 10")
        fieldset = Fieldset.objects.create(name="Terms", **own)
        column = Column.objects.create(name="Rent", fieldset=fieldset, **own)
        analyzer = Analyzer.objects.create(id="rent", task_name="tasks.rent", **own)
        extract = Extract.objects.create(corpus=self.corpus, fieldset=fieldset, **own)
        analysis = Analysis.objects.create(
            analyzer=analyzer, analyzed_corpus=self.corpus, **own
        )
        row = {"document": document, **own}
        results = (
            document,
            extract,
            analysis,
            Datacell.objects.create(extract=extract, column=column, **row),
            DocumentAnalysisRow.objects.create(extract=extract, **row),
            DocumentAnalysisRow.objects.create(analysis=analysis, **row),
        )
        self.set_public(True)
        self.assertEqual(self.is_public(*results, fieldset, analyzer), [True] * 8)
        self.set_public(False)
        # Other corpuses can use the fieldset and the analyzer.
        self.assertEqual(
            self.is_public(*results, fieldset, analyzer), [False] * 6 + [True] * 2
        )

    def test_annotations_keep_a_flag_that_gives_no_access(self):
        own = {"corpus": self.corpus, "creator": self.owner, "structural": True}
        own["document"] = self.upload("Rent is 10")
        rows = (Annotation.objects.create(**own), Relationship.objects.create(**own))
        for public in (True, False):
            self.set_public(public)
            self.assertEqual(self.is_public(*rows), [True] * 2)
            for row in rows:
                for user in (self.member, AnonymousUser()):
                    visible = type(row).objects.visible_to_user(user)
                    self.assertEqual(visible.filter(pk=row.pk).exists(), public)
                    self.assertEqual(row.user_can(user, P.READ), public)

    def test_import_with_an_old_instance_follows_the_corpus(self):
        self.set_public(True)
        old = Corpus.objects.get(pk=self.corpus.pk)
        self.set_public(False)
        source = Document.objects.create(title="Lease", creator=self.owner)
        copy, _, _ = old.add_document(document=source, user=self.owner)
        self.corpus.is_public = True  # what a running import still remembers
        self.assertEqual(self.is_public(copy, self.upload("Rent")), [False] * 2)

    def test_restoring_in_a_private_corpus_publishes_nothing(self):
        document = self.upload("Rent is 10")
        path = self.corpus.remove_document(document=document, user=self.owner)[0]
        DocumentLifecycleService.restore_document(self.owner, path)
        self.assertEqual(self.is_public(document), [False])

    def test_removing_a_document_closes_its_earlier_versions(self):
        self.set_public(True)
        self.corpus.refresh_from_db()
        versions = [self.upload(text) for text in ("one", "two", "three")]
        other = self.upload("stays", path="/other.txt")
        self.corpus.remove_document(document=versions[-1], user=self.owner)
        self.assertEqual(self.is_public(*versions, other), [False] * 3 + [True])

    def test_new_version_in_a_private_corpus_starts_private(self):
        shared = self.upload("Public summary", is_public=True)
        draft = self.upload("Confidential draft")
        self.assertEqual(draft.version_tree_id, shared.version_tree_id)
        self.assertEqual(self.is_public(shared, draft), [True, False])


class OwnRowsTests(PublicationCase):
    """Publishing decides for the publisher's rows only."""

    def rows(self, creator):
        fieldset = Fieldset.objects.create(
            name=f"Terms of {creator}", description="", creator=creator
        )
        analyzer = Analyzer.objects.create(
            id=f"analyzer-{creator}",
            description="",
            task_name=f"tasks.{creator}",
            creator=creator,
        )
        return (
            fieldset,
            analyzer,
            Extract.objects.create(
                name="Extract", corpus=self.corpus, fieldset=fieldset, creator=creator
            ),
            Analysis.objects.create(
                analyzer=analyzer, analyzed_corpus=self.corpus, creator=creator
            ),
        )

    def test_owner_publishes_and_closes_own_rows(self):
        own, others = self.rows(self.owner), self.rows(self.member)
        self.assertTrue(self.set_public(True).ok)
        self.assertEqual(self.is_public(*own), [True] * 4)
        self.assertEqual(self.is_public(*others), [False] * 4)

        self.set_public(False)
        # The fieldset and the analyzer can be in use elsewhere.
        self.assertEqual(self.is_public(*own), [True, True, False, False])

    def test_delegate_does_not_publish_the_owners_rows(self):
        own, others = self.rows(self.owner), self.rows(self.member)
        set_permissions_for_obj_to_user(
            self.member, self.corpus, [P.READ, P.PERMISSION]
        )
        self.assertTrue(self.set_public(True, self.member).ok)
        self.assertEqual(self.is_public(self.corpus), [True])
        self.assertEqual(self.is_public(*own), [False] * 4)
        self.assertEqual(self.is_public(*others), [True] * 4)

    def test_label_set_is_published_by_its_owner_only(self):
        for owner, expected in ((self.owner, True), (self.member, False)):
            with self.subTest(owner=owner.username):
                labels = LabelSet.objects.create(title=owner.username, creator=owner)
                label = AnnotationLabel.objects.create(
                    text="Clause", label_type=TOKEN_LABEL, creator=owner
                )
                labels.annotation_labels.add(label)
                Corpus.objects.filter(pk=self.corpus.pk).update(
                    label_set=labels, is_public=False
                )
                self.assertTrue(self.set_public(True).ok)
                self.assertEqual(self.is_public(labels, label), [expected] * 2)


class QueuedPublicationTests(PublicationCase):
    TASK = "opencontractserver.tasks.permissioning_tasks.make_corpus_public_task.si"

    def test_corpus_is_busy_until_the_queued_work_finishes(self):
        with patch(self.TASK):
            self.assertTrue(self.set_public(True).ok)
        for value in (False, True):
            result = self.set_public(value)
            self.assertEqual((result.ok, result.error), (False, CorpusService.BUSY))
        # ``self.corpus`` was read before the lock was taken.
        late = CorpusService.set_visibility(self.owner, self.corpus, True)
        self.assertEqual((late.ok, late.error), (False, CorpusService.BUSY))

        self.assertTrue(make_corpus_public_task(self.corpus.pk)["ok"])
        self.assertTrue(self.set_public(False).ok)
        self.corpus.refresh_from_db()
        self.assertFalse(self.corpus.is_public or self.corpus.backend_lock)

    def test_failed_work_releases_the_corpus(self):
        for case, failure, outcome in (
            (
                "queueing fails, and the caller hears about it",
                patch(self.TASK, side_effect=ConnectionError),
                self.assertRaises(ConnectionError),
            ),
            (
                "the queued work fails later",
                patch.object(
                    CorpusVisibilityService, "publish", side_effect=ValueError
                ),
                nullcontext(),
            ),
        ):
            with self.subTest(case):
                with failure, outcome:
                    self.set_public(True)
                self.corpus.refresh_from_db()
                self.assertFalse(self.corpus.is_public or self.corpus.backend_lock)


class PublicUploadTests(PublicationCase):
    def import_as(self, user):
        return import_document_for_user(
            user=user,
            file_bytes=b"Rent is 10",
            filename="lease.txt",
            title="Lease",
            description="",
            make_public=True,
            add_to_corpus_id=self.corpus.pk,
        )

    def test_public_upload_takes_the_right_to_publish(self):
        set_permissions_for_obj_to_user(self.member, self.corpus, [P.CRUD])
        denied = self.import_as(self.member)
        self.assertIsNone(denied.document)
        self.assertEqual(denied.error, CorpusVisibilityService.PUBLISH_DENIED)
        self.assertFalse(self.corpus.has_documents())

        self.assertTrue(self.import_as(self.owner).document.is_public)

        self.set_public(True)
        self.assertTrue(self.import_as(self.member).document.is_public)

    def test_public_archives_take_the_right_to_publish(self):
        set_permissions_for_obj_to_user(self.member, self.corpus, [P.CRUD])
        for user in (self.owner, self.member):
            user.is_usage_capped = False
            user.save()
        worker = WorkerAccount.create_with_user(name="Scanner", creator=self.owner)
        token, _ = CorpusAccessToken.create_token(
            worker_account=worker, corpus=self.corpus
        )
        archive = BytesIO()
        with ZipFile(archive, "w") as files:
            files.writestr("lease.txt", "Rent is 10")

        def bulk(user):
            return import_documents_zip_for_user(
                user=user,
                zip_source=archive.getvalue(),
                add_to_corpus_id=self.corpus.pk,
                make_public=True,
            )

        def tree(user, access_token=None):
            return import_zip_to_corpus_for_user(
                user=user,
                zip_source=archive.getvalue(),
                corpus_id=self.corpus.pk,
                make_public=True,
                access_token=access_token,
            )

        denied = CorpusVisibilityService.PUBLISH_DENIED
        for result in (bulk(self.member), tree(self.member), tree(self.owner, token)):
            self.assertEqual((result.job_id, result.error), (None, denied))
        for result in (bulk(self.owner), tree(self.owner)):
            self.assertIsNone(result.error)


class ReconcileCommandTests(PublicationCase):
    def run_command(self, *args):
        out = StringIO()
        call_command("reconcile_corpus_visibility", *args, stdout=out)
        return out.getvalue()

    def test_reports_first_and_closes_on_request(self):
        first = self.upload("Rent is 10")
        self.upload("Rent is 12")
        Document.objects.filter(pk=first.pk).update(is_public=True)
        fork = Corpus.objects.create(
            title="Fork", creator=self.member, parent=self.corpus, is_public=True
        )

        with CaptureQueriesContext(connection) as queries:
            report = self.run_command()
        self.assertFalse([q["sql"] for q in queries if "UPDATE" in q["sql"]])
        self.assertIn(
            f"Corpus {self.corpus.pk} 'Deals' of {self.owner}: 1 Document\n"
            f"  Documents: {first.pk}\n",
            report,
        )
        self.assertIn(f"Corpus {fork.pk} is a public fork", report)
        self.assertEqual(self.is_public(first), [True])

        self.assertIn("Found 0", self.run_command("--corpus", str(fork.pk)))
        applied = self.run_command("--apply")
        self.assertEqual(applied, report.replace("Found", "Closed"))
        self.assertEqual(self.is_public(first, fork), [False, True])

    def test_personal_corpus_is_closed_only_by_name(self):
        self.corpus = Corpus.get_or_create_personal_corpus(self.owner)
        shared = self.upload("Published on purpose", is_public=True)
        self.assertIn("Closed 0", self.run_command("--apply"))
        self.assertEqual(self.is_public(shared), [True])
        self.run_command("--apply", "--corpus", str(self.corpus.pk))
        self.assertEqual(self.is_public(shared), [False])

    def test_trash_of_a_public_corpus_is_closed(self):
        self.set_public(True)
        self.corpus.refresh_from_db()
        trashed, live = self.upload("Old", path="/old.txt"), self.upload("New")
        self.corpus.remove_document(document=trashed, user=self.owner)
        Document.objects.filter(pk=trashed.pk).update(is_public=True)  # legacy row
        self.assertIn(f"Documents: {trashed.pk}\n", self.run_command("--apply"))
        self.assertEqual(self.is_public(trashed, live), [False, True])

    def test_corpus_published_during_the_run_stays_open(self):
        first, own = self.corpus, {"creator": self.owner}
        self.upload("Rent is 10", is_public=True)
        self.corpus = Corpus.objects.create(title="Later", **own)
        fieldset = Fieldset.objects.create(name="Terms", **own)
        extract = Extract.objects.create(corpus=self.corpus, fieldset=fieldset, **own)
        publish = self.set_public

        class Output(StringIO):
            def write(self, text):
                if text.startswith(f"Corpus {first.pk}"):
                    publish(True)
                return super().write(text)

        call_command("reconcile_corpus_visibility", "--apply", stdout=Output())
        self.assertEqual(self.is_public(self.corpus, extract), [True] * 2)

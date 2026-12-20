"""Extracts always finish, and corpus-action and benchmark cells stay in scope.

``run_extract`` and ``process_corpus_action`` dispatch cells through
``extract_orchestrator_tasks.dispatch_extract_cells``. These tests drive
Celery's own chord-failure path (``Backend.chord_error_from_stack``) on the
chord body it builds, and run corpus actions end to end with a scripted model.
Actions that fire once an upload is parsed run as the user who added it.
"""

from contextlib import contextmanager
from unittest.mock import patch

from celery import current_app
from celery.exceptions import ChordError
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings

from opencontractserver.constants.extraction import EXTRACT_SCOPE_SKIP_REASON
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
    CorpusActionExecution,
    CorpusActionTrigger,
)
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.extracts.services import ExtractService
from opencontractserver.tasks.corpus_tasks import process_corpus_action
from opencontractserver.tasks.doc_tasks import set_doc_lock_state
from opencontractserver.tasks.extract_orchestrator_tasks import run_extract
from opencontractserver.tests.cell_model import cell_answer
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

User = get_user_model()
Status = CorpusActionExecution.Status


@contextmanager
def queued_chord():
    """Run with eager mode off and yield the patched ``chord``.

    Celery reads ``task_always_eager`` lazily from Django settings, so
    ``override_settings`` is the lever (see ``test_chunk_tasks.py``). The
    scripted model guards against cells running for real if no chord is built.
    """
    with override_settings(CELERY_TASK_ALWAYS_EAGER=False), patch(
        "opencontractserver.tasks.extract_orchestrator_tasks.chord"
    ) as c, cell_answer(lambda prompt: "Acme Holdings"):
        yield c


def fail_chord_header(chord_mock):
    """What Celery does when a header task fails: skip the body, run its errbacks."""
    body = chord_mock.return_value.call_args.args[0]
    body.freeze()
    try:  # Celery calls this from an ``except`` block; it reads the live stack.
        raise ChordError("a cell task raised")
    except ChordError as exc:
        current_app.backend.chord_error_from_stack(body, exc)


class ExtractDispatchTestCase(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="dispatch-owner")
        self.corpus = Corpus.objects.create(title="Contracts", creator=self.owner)
        self.document = self.add_document(self.corpus, self.owner, "Agreement")
        self.fieldset = Fieldset.objects.create(name="Parties", creator=self.owner)
        Column.objects.create(
            name="Buyer",
            query="Who buys?",
            output_type="str",
            fieldset=self.fieldset,
            creator=self.owner,
        )

    def add_document(self, corpus, user, title):
        document, _, _ = corpus.add_document(
            document=Document.objects.create(
                title=title,
                creator=user,
                file_type="text/plain",
                txt_extract_file=ContentFile(
                    b"The buyer is Acme Holdings.", name=f"{title}.txt"
                ),
            ),
            user=user,
        )
        return document


class ExtractAlwaysFinishesTests(ExtractDispatchTestCase):
    def test_failed_cell_task_still_completes_a_run_extract(self):
        extract = Extract.objects.create(
            name="Run", corpus=self.corpus, fieldset=self.fieldset, creator=self.owner
        )
        set_permissions_for_obj_to_user(self.owner, extract, [PermissionTypes.CRUD])
        extract.documents.add(self.document)
        with queued_chord() as chord:
            run_extract(extract.pk, self.owner.pk)
        self.assertEqual(len(chord.call_args.args[0].tasks), 1)
        extract.refresh_from_db()
        self.assertIsNone(extract.finished)

        fail_chord_header(chord)
        extract.refresh_from_db()
        self.assertIsNotNone(extract.finished)

    def test_failed_cell_task_still_completes_a_corpus_action(self):
        action = CorpusAction.objects.create(
            corpus=self.corpus,
            fieldset=self.fieldset,
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
            creator=self.owner,
        )
        with self.captureOnCommitCallbacks() as callbacks:
            process_corpus_action.si(
                self.corpus.pk, [self.document.pk], self.owner.pk
            ).apply()
        with queued_chord() as chord:
            for callback in callbacks:
                callback()

        fail_chord_header(chord)
        extract = Extract.objects.get(corpus_action=action)
        self.assertIsNotNone(extract.finished)
        execution = CorpusActionExecution.objects.get(corpus_action=action)
        self.assertEqual(execution.status, Status.COMPLETED)


class CorpusActionScopeTests(ExtractDispatchTestCase):
    def run_action(self, corpus, documents, user):
        with cell_answer(lambda prompt: "Acme Holdings"), self.captureOnCommitCallbacks(
            execute=True
        ):
            process_corpus_action.si(
                corpus.pk, [d.pk for d in documents], user.pk
            ).apply()

    def test_skips_documents_its_runner_cannot_read(self):
        colleague = User.objects.create_user(username="dispatch-colleague")
        private = self.add_document(self.corpus, colleague, "Private")
        self.assertFalse(private.user_can(self.owner, PermissionTypes.READ))
        action = CorpusAction.objects.create(
            corpus=self.corpus,
            fieldset=self.fieldset,
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
            creator=self.owner,
        )
        self.run_action(self.corpus, [self.document, private], self.owner)

        extract = Extract.objects.get(corpus_action=action)
        cells = Datacell.objects.filter(extract=extract)
        self.assertEqual(
            set(cells.values_list("document_id", flat=True)), {self.document.pk}
        )
        self.assertIsNotNone(cells.get().completed)
        self.assertIsNotNone(extract.finished)
        skipped = CorpusActionExecution.objects.get(
            corpus_action=action, document=private
        )
        self.assertEqual(skipped.status, Status.SKIPPED)
        self.assertEqual(
            skipped.execution_metadata["skip_reason"], EXTRACT_SCOPE_SKIP_REASON
        )
        ran = CorpusActionExecution.objects.get(
            corpus_action=action, document=self.document
        )
        self.assertEqual(ran.status, Status.COMPLETED)

    def test_action_rows_show_in_its_extract(self):
        action = CorpusAction.objects.create(
            corpus=self.corpus,
            fieldset=self.fieldset,
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
            creator=self.owner,
        )
        self.run_action(self.corpus, [self.document], self.owner)

        extract = Extract.objects.get(corpus_action=action)
        rows = ExtractService.get_extract_datacells(extract, self.owner)
        self.assertEqual(
            list(rows.values_list("document_id", flat=True)), [self.document.pk]
        )

    def test_all_corpuses_action_extracts_in_the_triggering_corpus(self):
        installer = User.objects.create_user(username="installer", is_superuser=True)
        home = Corpus.objects.create(title="Action home", creator=installer)
        set_permissions_for_obj_to_user(
            installer, self.fieldset, [PermissionTypes.READ]
        )
        action = CorpusAction.objects.create(
            corpus=home,
            fieldset=self.fieldset,
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
            run_on_all_corpuses=True,
            creator=installer,
        )
        self.run_action(self.corpus, [self.document], self.owner)

        extract = Extract.objects.get(corpus_action=action)
        self.assertEqual(extract.corpus, self.corpus)
        self.assertEqual(extract.creator, self.corpus.creator)
        self.assertFalse(
            ExtractService.check_extract_permission(installer, extract.pk)[0]
        )
        cell = Datacell.objects.get(extract=extract)
        self.assertIsNone(cell.failed, cell.stacktrace)
        self.assertEqual(cell.data, {"data": "Acme Holdings"})

    def test_all_corpuses_action_keeps_one_extract_per_triggering_corpus(self):
        self.owner.is_superuser = True
        self.owner.save(update_fields=["is_superuser"])
        home = Corpus.objects.create(title="Action home", creator=self.owner)
        other = Corpus.objects.create(title="Leases", creator=self.owner)
        lease = self.add_document(other, self.owner, "Lease")
        action = CorpusAction.objects.create(
            corpus=home,
            fieldset=self.fieldset,
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
            run_on_all_corpuses=True,
            creator=self.owner,
        )
        self.run_action(self.corpus, [self.document], self.owner)
        self.run_action(other, [lease], self.owner)

        extracts = Extract.objects.filter(corpus_action=action)
        self.assertEqual(
            {
                e.corpus_id: set(
                    e.extracted_datacells.values_list("document_id", flat=True)
                )
                for e in extracts
            },
            {self.corpus.pk: {self.document.pk}, other.pk: {lease.pk}},
        )


class PostParseRunnerTests(ExtractDispatchTestCase):
    """A collaborator's private upload, which the corpus owner cannot read."""

    def setUp(self):
        super().setUp()
        self.colleague = User.objects.create_user(username="dispatch-uploader")
        set_permissions_for_obj_to_user(
            self.colleague, self.corpus, [PermissionTypes.CRUD]
        )
        self.action = CorpusAction.objects.create(
            corpus=self.corpus,
            fieldset=self.fieldset,
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
            creator=self.owner,
        )
        self.upload = Document.objects.create(
            title="Upload",
            creator=self.colleague,
            file_type="text/plain",
            txt_extract_file=ContentFile(
                b"The buyer is Acme Holdings.", name="Upload.txt"
            ),
            backend_lock=True,
        )
        DocumentPath.objects.create(
            document=self.upload,
            corpus=self.corpus,
            path="/Upload.txt",
            version_number=1,
            is_current=True,
            is_deleted=False,
            creator=self.colleague,
        )
        self.assertFalse(self.upload.user_can(self.owner, PermissionTypes.READ))

    def run_as(self, user, documents):
        with cell_answer(lambda prompt: "Acme Holdings"), self.captureOnCommitCallbacks(
            execute=True
        ):
            process_corpus_action.si(
                self.corpus.pk, [d.pk for d in documents], user.pk
            ).apply()

    def finish_parsing(self):
        """Unlock the upload; return the runner of the actions it queued."""
        with patch(
            "opencontractserver.tasks.corpus_tasks.process_corpus_action.delay"
        ) as queued:
            set_doc_lock_state(locked=False, doc_id=self.upload.pk)
        self.assertEqual(queued.call_count, 1)
        runner = User.objects.get(pk=queued.call_args.kwargs["user_id"])
        self.run_as(runner, [self.upload])
        return runner

    def test_runs_as_the_user_who_added_the_document(self):
        self.assertEqual(self.finish_parsing(), self.colleague)

        cell = Datacell.objects.get(
            extract__corpus_action=self.action, document=self.upload
        )
        self.assertEqual(cell.creator, self.colleague)
        assert cell.extract is not None
        self.assertEqual(cell.extract.creator, self.owner)
        self.assertFalse(
            ExtractService.check_extract_permission(self.colleague, cell.extract.pk)[0]
        )
        self.assertEqual(cell.data, {"data": "Acme Holdings"})
        execution = CorpusActionExecution.objects.get(
            corpus_action=self.action, document=self.upload
        )
        self.assertEqual(execution.status, Status.COMPLETED)

    def test_later_runner_needs_explicit_access_to_shared_extract(self):
        self.run_as(self.owner, [self.document])
        self.finish_parsing()

        extract = Extract.objects.get(corpus_action=self.action)
        self.assertEqual(extract.creator, self.owner)
        visible, _ = ExtractService.check_extract_permission(self.colleague, extract.pk)
        self.assertFalse(visible)
        set_permissions_for_obj_to_user(self.colleague, extract, [PermissionTypes.READ])

        def rows_for(user):
            return set(
                ExtractService.get_extract_datacells(extract, user).values_list(
                    "document_id", flat=True
                )
            )

        self.assertEqual(rows_for(self.colleague), {self.upload.pk})
        self.assertEqual(rows_for(self.owner), {self.document.pk})


class BenchmarkLoaderScopeTests(TestCase):
    def test_loader_creates_no_cells_outside_the_extract_scope(self):
        from opencontractserver.benchmarks.adapters.legalbench_rag import (
            LegalBenchRAGAdapter,
        )
        from opencontractserver.benchmarks.loader import load_benchmark_into_corpus
        from opencontractserver.tests.test_benchmarks import MICRO_FIXTURE

        user = User.objects.create_user(username="benchmark-scope")
        with patch(
            "opencontractserver.benchmarks.loader.ExtractService."
            "filter_documents_in_scope",
            return_value=Document.objects.none(),
        ) as scope:
            loaded = load_benchmark_into_corpus(
                LegalBenchRAGAdapter(root=MICRO_FIXTURE),
                user=user,
                use_eager_ingestion=True,
            )
        self.assertEqual(scope.call_args.args[:2], (user, loaded.corpus))
        self.assertEqual(loaded.datacells, [])
        self.assertFalse(loaded.extract.documents.exists())

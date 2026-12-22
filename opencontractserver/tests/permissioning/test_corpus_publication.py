"""Publishing a corpus, closing it again, and what moves along with it."""

from io import StringIO

from django.contrib.auth.models import AnonymousUser
from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import Annotation, Relationship
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import CorpusService, DocumentLifecycleService
from opencontractserver.documents.models import Document, DocumentAnalysisRow
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User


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

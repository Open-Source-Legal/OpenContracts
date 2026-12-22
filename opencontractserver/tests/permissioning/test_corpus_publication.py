"""Publishing a corpus, closing it again, and what moves along with it."""

from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import CorpusService
from opencontractserver.documents.models import Document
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

        report = self.run_command()
        self.assertIn(f"Corpus {self.corpus.pk}: 1 row(s)", report)
        self.assertIn(f"Corpus {fork.pk} is a public fork", report)
        self.assertEqual(self.is_public(first), [True])

        self.assertIn("Found 0", self.run_command("--corpus", str(fork.pk)))
        self.assertIn("Closed 1", self.run_command("--apply"))
        self.assertEqual(self.is_public(first, fork), [False, True])

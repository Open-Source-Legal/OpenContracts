"""Importing an export where the corpus already has a document at the same path."""

from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings

from opencontractserver.annotations.models import LabelSet
from opencontractserver.constants.document_processing import (
    CAML_ARTICLE_TITLE,
)
from opencontractserver.corpuses.models import Corpus, CorpusFolder
from opencontractserver.corpuses.services import CorpusService
from opencontractserver.document_imports import services
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.tasks.export_tasks_v2 import build_corpus_v2_zip
from opencontractserver.tasks.import_tasks_v2 import import_corpus_v2_from_bytes
from opencontractserver.tests._corpus_fixture import _MINIMAL_PDF_BYTES

BRANDING_TASK = "opencontractserver.tasks.corpus_tasks.generate_corpus_branding.delay"


class CorpusImportPathTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            "importer", password="x", is_usage_capped=False
        )
        self.source = Corpus.objects.create(
            title="Source",
            creator=self.user,
            label_set=LabelSet.objects.create(title="Labels", creator=self.user),
        )
        folder = CorpusFolder.objects.create(
            name="Leases", corpus=self.source, creator=self.user
        )
        document = Document.objects.create(
            title="Lease",
            creator=self.user,
            file_type="application/pdf",
            page_count=1,
            pdf_file=ContentFile(_MINIMAL_PDF_BYTES, "lease.pdf"),
            txt_extract_file=ContentFile(b"lease", "lease.txt"),
            pawls_parse_file=ContentFile(b"[]", "lease.json"),
        )
        self.source.add_document(
            document=document, user=self.user, path="/Leases/lease.pdf", folder=folder
        )
        CorpusService.ensure_readme_caml_default(self.user, self.source)
        self.export = build_corpus_v2_zip(self.source.pk, self.user)
        self.addCleanup(self.export.close)

    def _live_paths(self, corpus) -> dict[str, str | None]:
        return {
            path.path: path.folder and path.folder.name
            for path in DocumentPath.objects.filter(
                corpus=corpus, is_current=True, is_deleted=False
            ).select_related("folder")
        }

    @override_settings(CORPUS_AUTO_BRANDING_ENABLED=True)
    def test_a_corpus_made_for_an_import_is_not_given_a_generated_article(self):
        with mock.patch(BRANDING_TASK) as branding, mock.patch.object(
            services, "chain"
        ), self.captureOnCommitCallbacks(execute=True):
            Corpus.objects.create(title="By hand", creator=self.user)
            result = services.import_corpus_export_for_user(
                user=self.user, zip_source=self.export.read()
            )
        self.assertIsNone(result.error)
        assert result.corpus is not None
        self.assertNotIn(
            result.corpus.pk,
            [call.kwargs["corpus_id"] for call in branding.call_args_list],
        )
        branding.assert_called_once()

    def test_import_into_an_empty_corpus_restores_every_path(self):
        target = Corpus.objects.create(title="Target", creator=self.user)
        self.assertEqual(
            import_corpus_v2_from_bytes(self.export, self.user.pk, target.pk),
            target.pk,
        )
        self.assertEqual(self._live_paths(target), self._live_paths(self.source))
        self.assertIn(CAML_ARTICLE_TITLE, self._live_paths(target))

    def test_a_path_in_use_does_not_abort_the_import(self):
        """It used to stop at the first one, without the rest of the export."""
        target = Corpus.objects.create(title="Target", creator=self.user)
        CorpusService.ensure_readme_caml_default(self.user, target)
        before = DocumentPath.objects.get(corpus=target, is_current=True)

        self.assertEqual(
            import_corpus_v2_from_bytes(self.export, self.user.pk, target.pk),
            target.pk,
        )

        after = self._live_paths(target)
        self.assertEqual(after["/Leases/lease.pdf"], "Leases")
        self.assertEqual(len(after), 2)  # its own article and the lease
        before.refresh_from_db()
        self.assertTrue(before.is_current)
        self.assertEqual(before.path, CAML_ARTICLE_TITLE)

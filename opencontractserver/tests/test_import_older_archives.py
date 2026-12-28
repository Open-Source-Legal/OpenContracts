"""Archives that do not say for sure which document something is about."""

import io
import json
import zipfile
from collections.abc import Callable
from typing import Any

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import TestCase

from opencontractserver.conversations.models import Conversation
from opencontractserver.corpuses.models import Corpus, CorpusFolder
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.tasks.export_tasks_v2 import build_corpus_v2_zip
from opencontractserver.tasks.import_tasks_v2 import import_corpus_v2_from_bytes
from opencontractserver.tests._corpus_fixture import _MINIMAL_PDF_BYTES


class OlderArchiveTests(TestCase):
    """The corpus has two documents, each in a folder and with a public thread."""

    def setUp(self):
        self.user = get_user_model().objects.create_user("owner", is_usage_capped=False)
        self.source = Corpus.objects.create(title="Source", creator=self.user)
        for number, title in enumerate(("Lease", "Offer")):
            original = Document.objects.create(
                title=title, creator=self.user, pdf_file_hash=str(number) * 64
            )
            original.pdf_file.save("file.pdf", ContentFile(_MINIMAL_PDF_BYTES))
            folder = CorpusFolder.objects.create(
                name=f"Folder of {title}", corpus=self.source, creator=self.user
            )
            document, _, _ = self.source.add_document(
                document=original, user=self.user, folder=folder
            )
            Conversation.objects.create(
                title=f"About {title}",
                creator=self.user,
                is_public=True,
                conversation_type="thread",
                chat_with_corpus=self.source,
                chat_with_document=document,
            )

    def import_with(self, edit: Callable[[dict[str, Any]], None]) -> Corpus:
        """Import an archive of the corpus after ``edit`` has changed its data."""
        changed = io.BytesIO()
        with (
            build_corpus_v2_zip(
                self.source.pk, self.user, include_conversations=True
            ) as archive,
            zipfile.ZipFile(archive) as before,
            zipfile.ZipFile(changed, "w") as after,
        ):
            for name in before.namelist():
                content = before.read(name)
                if name == "data.json":
                    data = json.loads(content)
                    edit(data)
                    content = json.dumps(data).encode()
                after.writestr(name, content)
        changed.seek(0)
        pk = import_corpus_v2_from_bytes(changed, self.user.pk, None)
        return Corpus.objects.get(pk=pk)

    def threads(self, corpus: Corpus) -> dict[str, tuple[Any, ...]]:
        """What each thread that was imported is about, and whether it is public."""
        imported = Conversation.objects.exclude(chat_with_corpus=self.source)
        for thread in imported:
            self.assertIn(thread.chat_with_corpus, (corpus, None))
        return {
            thread.title: (
                thread.chat_with_corpus and thread.chat_with_corpus.title,
                thread.chat_with_document and thread.chat_with_document.title,
                thread.is_public,
            )
            for thread in imported
        }

    def folders(self, corpus: Corpus) -> dict[str, str | None]:
        paths = DocumentPath.objects.live(corpus=corpus)
        return dict(paths.values_list("document__title", "folder__name"))

    def test_an_archive_as_it_is_made_now(self):
        corpus = self.import_with(lambda data: None)
        titles = ("Lease", "Offer")
        self.assertEqual(
            self.threads(corpus),
            {f"About {title}": ("Source", title, True) for title in titles},
        )
        self.assertEqual(
            self.folders(corpus), {title: f"Folder of {title}" for title in titles}
        )

    def test_documents_without_the_hash_that_their_threads_name(self):
        """The threads are kept, but for nobody else than the importer."""

        def drop_hashes(data):
            for document in data["annotated_docs"].values():
                del document["pdf_file_hash"]

        corpus = self.import_with(drop_hashes)
        private = (None, None, False)
        self.assertEqual(
            self.threads(corpus), {"About Lease": private, "About Offer": private}
        )

    def test_two_documents_with_the_same_hash(self):
        """Neither gets the thread or the folder of the other one."""

        def same_hash(data):
            for document in data["annotated_docs"].values():
                document["pdf_file_hash"] = "a" * 64
            for path in data["document_paths"]:
                path["document_ref"] = "a" * 64
            for thread in data["conversations"]:
                thread["chat_with_document_hash"] = "a" * 64

        corpus = self.import_with(same_hash)
        private = (None, None, False)
        self.assertEqual(
            self.threads(corpus), {"About Lease": private, "About Offer": private}
        )
        self.assertEqual(self.folders(corpus), {"Lease": None, "Offer": None})

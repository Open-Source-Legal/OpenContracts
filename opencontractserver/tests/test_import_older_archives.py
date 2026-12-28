"""Archives that do not say for sure which document something is about."""

import hashlib
import io
import json
import zipfile
from collections.abc import Callable
from typing import Any

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import TestCase

from opencontractserver.constants.document_processing import (
    CAML_ARTICLE_TITLE,
    MARKDOWN_MIME_TYPE,
)
from opencontractserver.conversations.models import Conversation
from opencontractserver.corpuses.models import Corpus, CorpusFolder
from opencontractserver.corpuses.services import CorpusService
from opencontractserver.corpuses.services.description_cache import (
    refresh_description_cache_for_corpus,
)
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.extracts.models import Column, Datacell, Fieldset
from opencontractserver.extracts.services import MetadataService
from opencontractserver.tasks.export_tasks_v2 import build_corpus_v2_zip
from opencontractserver.tasks.import_tasks_v2 import import_corpus_v2_from_bytes
from opencontractserver.tests._corpus_fixture import _MINIMAL_PDF_BYTES


class OlderArchiveTests(TestCase):
    """Each document of the corpus has a folder, a public thread and a metadata value."""

    def setUp(self):
        self.user = get_user_model().objects.create_user("owner", is_usage_capped=False)
        self.source = Corpus.objects.create(title="Source", creator=self.user)
        self.column = Column.objects.create(
            name="Kind",
            fieldset=Fieldset.objects.create(
                name="Kinds", corpus=self.source, creator=self.user
            ),
            output_type="str",
            data_type="STRING",
            is_manual_entry=True,
            creator=self.user,
        )
        self.documents = {}
        for number, title in enumerate(("Lease", "Offer", "Will")):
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
            self.documents[title] = document
            MetadataService.set_value(self.user, document, self.column, title)
            Conversation.objects.create(
                title=f"About {title}",
                creator=self.user,
                is_public=True,
                conversation_type="thread",
                chat_with_corpus=self.source,
                chat_with_document=document,
            )

    def import_with(
        self,
        edit: Callable[[dict[str, Any]], None],
        target: Corpus | None = None,
        name_file: Callable[[str, bytes], str | None] = lambda title, content: None,
        reingest: bool = False,
    ) -> Corpus:
        """Import an archive of the corpus after ``edit`` has changed its data.

        ``name_file`` can give the file of a document another name, by the title of the
        document and what is in the file.
        """
        changed = io.BytesIO()
        with (
            build_corpus_v2_zip(
                self.source.pk, self.user, include_conversations=True
            ) as archive,
            zipfile.ZipFile(archive) as before,
            zipfile.ZipFile(changed, "w") as after,
        ):
            data = json.loads(before.read("data.json"))
            documents = data["annotated_docs"]
            renamed = {
                name: name_file(document["title"], before.read(name)) or name
                for name, document in documents.items()
            }
            data["annotated_docs"] = {
                renamed[name]: document for name, document in documents.items()
            }
            edit(data)
            after.writestr("data.json", json.dumps(data))
            for name in set(before.namelist()) - {"data.json"}:
                after.writestr(renamed.get(name, name), before.read(name))
        changed.seek(0)
        pk = import_corpus_v2_from_bytes(
            changed,
            self.user.pk,
            target.pk if target else None,
            reingest_and_remap=reingest,
        )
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

    def values(self, corpus: Corpus) -> dict[str, Any]:
        """The metadata value of each document that has one."""
        cells = Datacell.objects.filter(document__path_records__corpus=corpus)
        return {
            title: data["value"]
            for title, data in cells.values_list("document__title", "data")
        }

    def write_article(self, corpus: Corpus):
        assert CorpusService.update_description(self.user, corpus, "# About").ok
        refresh_description_cache_for_corpus(corpus.pk)

    @staticmethod
    def give_hash(data: dict[str, Any], *titles: str):
        """Name these documents by the same hash everywhere, as older archives do."""
        shared = "a" * 64
        names = {
            data["annotated_docs"][name]["pdf_file_hash"] or name: name
            for name in data["annotated_docs"]
            if data["annotated_docs"][name]["title"] in titles
        }
        for ref, name in names.items():
            data["annotated_docs"][name]["pdf_file_hash"] = shared
            for rows, key in (
                (data["document_paths"], "document_ref"),
                (data["conversations"], "chat_with_document_hash"),
                (data["metadata_schema"]["datacells"], "document_ref"),
            ):
                for row in rows:
                    if row[key] in (ref, name):
                        row[key] = shared

    def assert_unclear(self, corpus: Corpus, *titles: str):
        """What is about these is on no document. The rest is where it belongs."""
        clear = {"Lease", "Offer", "Will"} - {*titles}
        about: dict[str, tuple[Any, ...]] = {
            title: (corpus.title, title, True) for title in clear
        }
        about.update({title: (None, None, False) for title in titles})
        self.assertEqual(
            self.threads(corpus),
            {f"About {title}": expected for title, expected in about.items()},
        )
        self.assertEqual(self.values(corpus), {title: title for title in clear})
        folders = self.folders(corpus)
        for title in {"Lease", "Offer", "Will"} & folders.keys():
            folder = f"Folder of {title}" if title in clear else None
            self.assertEqual(folders[title], folder)

    def test_an_archive_as_it_is_made_now(self):
        self.assert_unclear(self.import_with(lambda data: None))

    def test_documents_without_the_hash_that_their_threads_name(self):
        """The threads are kept, but for nobody else than the importer."""

        def drop_hashes(data):
            for document in data["annotated_docs"].values():
                del document["pdf_file_hash"]

        corpus = self.import_with(drop_hashes)
        self.assertEqual(set(self.threads(corpus).values()), {(None, None, False)})

    def test_a_file_with_the_number_of_a_document_that_is_missing(self):
        """The thread names a hash that is not there, so the number proves nothing."""

        def leave_out_the_lease(data):
            documents = data["annotated_docs"]
            (lease,) = (n for n in documents if documents[n]["title"] == "Lease")
            del documents[lease]
            for document in documents.values():
                del document["pdf_file_hash"]

        number = self.documents["Lease"].pk
        corpus = self.import_with(
            leave_out_the_lease,
            name_file=lambda title, content: (
                f"document_{number}.placeholder" if title == "Offer" else None
            ),
        )
        self.assertEqual(self.threads(corpus)["About Lease"], (None, None, False))

    def test_a_file_that_is_named_by_its_own_hash(self):
        """It is one document by both names, also if the archive leaves out the hash."""

        def leave_out_the_hash(data):
            documents = data["annotated_docs"]
            (name,) = (n for n in documents if documents[n]["title"] == "Lease")
            self.give_hash(data, "Lease")
            data.update(json.loads(json.dumps(data).replace("a" * 64, name)))
            del data["annotated_docs"][name]["pdf_file_hash"]

        corpus = self.import_with(
            leave_out_the_hash,
            name_file=lambda title, content: (
                hashlib.sha256(content).hexdigest() if title == "Lease" else None
            ),
            reingest=True,  # Only then the import finds the hash out itself.
        )
        self.assert_unclear(corpus)

    def test_two_documents_with_the_same_hash(self):
        """Neither gets the thread, the value or the folder of the other one."""
        corpus = self.import_with(lambda data: self.give_hash(data, "Lease", "Offer"))
        self.assert_unclear(corpus, "Lease", "Offer")

    def test_a_hash_that_is_also_the_name_of_a_file(self):
        """Of another document, so what names it can be about both."""

        def name_alike(data):
            self.give_hash(data, "Lease", "Offer")
            documents = data["annotated_docs"]
            (offer,) = (n for n in documents if documents[n]["title"] == "Offer")
            text = json.dumps(data).replace("a" * 64, offer)
            data.update(json.loads(text))
            data["annotated_docs"][offer]["pdf_file_hash"] = None

        self.assert_unclear(self.import_with(name_alike), "Lease", "Offer")

    def test_one_of_two_documents_that_shared_their_file(self):
        """The archive lost the other one, but still says where it was."""

        def lose_one(data):
            self.give_hash(data, "Lease", "Offer")
            documents = data["annotated_docs"]
            for name in [n for n in documents if documents[n]["title"] == "Lease"]:
                del documents[name]

        corpus = self.import_with(lose_one)
        self.assert_unclear(corpus, "Lease", "Offer")
        self.assertEqual(set(self.folders(corpus)), {"Offer", "Will"})

    def test_one_of_two_documents_that_shared_a_file_without_a_hash(self):
        """Both have the name of that file, so only the two values show that it is two."""

        def lose_one(data):
            self.give_hash(data, "Lease", "Offer")
            documents = data["annotated_docs"]
            lost, kept = (
                next(n for n in documents if documents[n]["title"] == title)
                for title in ("Lease", "Offer")
            )
            del documents[lost]
            documents[kept]["pdf_file_hash"] = None
            for cell in data["metadata_schema"]["datacells"]:
                if cell["document_ref"] == "a" * 64:
                    cell["document_ref"] = kept

        corpus = self.import_with(lose_one)
        self.assertEqual(self.values(corpus), {"Will": "Will"})

    def test_an_archive_that_lists_no_paths(self):
        corpus = self.import_with(lambda data: data.update(document_paths=None))
        self.assertEqual(set(self.folders(corpus)), {"Lease", "Offer", "Will"})

    def test_the_article_of_another_corpus_among_the_documents(self):
        """The reference tells the two apart, whichever comes first in the archive."""
        self.write_article(self.source)
        other = Document.objects.create(
            title=CAML_ARTICLE_TITLE,
            creator=self.user,
            file_type=MARKDOWN_MIME_TYPE,
            pdf_file_hash="f" * 64,
            txt_extract_file=ContentFile(b"# Other matter", "other.md"),
            pdf_file=ContentFile(b"# Other matter", "other.md"),
        )
        self.source.add_document(
            document=other, user=self.user, path="/documents/Other"
        )
        for other_last in (True, False):

            def put_in_order(data, other_last=other_last):
                documents = data["annotated_docs"].items()
                is_other = {
                    name: doc["pdf_file_hash"] == "f" * 64 for name, doc in documents
                }
                data["annotated_docs"] = dict(
                    sorted(documents, key=lambda row: is_other[row[0]] is other_last)
                )

            with self.subTest(other_last=other_last):
                corpus = self.import_with(put_in_order)
                paths = DocumentPath.objects.live(corpus=corpus)
                article = paths.get(path=CAML_ARTICLE_TITLE).document
                self.assertEqual(article.txt_extract_file.read(), b"# About")
                refresh_description_cache_for_corpus(corpus.pk)
                corpus.refresh_from_db()
                self.assertEqual(corpus.description, "About")

    def test_an_article_with_the_hash_of_a_document(self):
        """Its path tells it apart, so the corpus keeps its description."""
        self.write_article(self.source)
        corpus = self.import_with(
            lambda data: self.give_hash(data, "Lease", CAML_ARTICLE_TITLE)
        )
        self.assert_unclear(corpus, "Lease")
        paths = DocumentPath.objects.live(corpus=corpus, path=CAML_ARTICLE_TITLE)
        self.assertEqual(paths.get().document.title, CAML_ARTICLE_TITLE)
        refresh_description_cache_for_corpus(corpus.pk)
        corpus.refresh_from_db()
        self.assertEqual(corpus.description, "About")

    def test_a_document_with_the_hash_of_an_article_that_is_left_out(self):
        """The corpus keeps its own article, but the thread can be about the other one."""
        target = Corpus.objects.create(title="Target", creator=self.user)
        for corpus in (self.source, target):
            self.write_article(corpus)
        self.import_with(
            lambda data: self.give_hash(data, "Lease", CAML_ARTICLE_TITLE), target
        )
        self.assert_unclear(target, "Lease")

    def test_a_document_with_two_paths(self):
        """It is one document in the archive, and what is about it stays with it."""
        DocumentPath.objects.create(
            document=self.documents["Lease"],
            corpus=self.source,
            path="/documents/Second",
            version_number=1,
            is_current=True,
            is_deleted=False,
            creator=self.user,
        )
        corpus = self.import_with(lambda data: None)
        self.assertEqual(DocumentPath.objects.live(corpus=corpus).count(), 3)
        about = {title: ("Source", title, True) for title in self.documents}
        self.assertEqual(
            self.threads(corpus),
            {f"About {title}": expected for title, expected in about.items()},
        )
        self.assertEqual(self.values(corpus), {title: title for title in about})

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
    FORMER_CAML_ARTICLE_PATHS,
    MARKDOWN_MIME_TYPE,
)
from opencontractserver.conversations.models import Conversation
from opencontractserver.corpuses.models import Corpus, CorpusFolder
from opencontractserver.corpuses.services import CorpusDocumentService, CorpusService
from opencontractserver.corpuses.services.description_cache import (
    refresh_description_cache_for_corpus,
)
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.extracts.models import Column, Datacell, Fieldset
from opencontractserver.extracts.services import MetadataService
from opencontractserver.tasks.export_tasks_v2 import build_corpus_v2_zip
from opencontractserver.tasks.import_tasks_v2 import import_corpus_v2_from_bytes
from opencontractserver.tests._corpus_fixture import _MINIMAL_PDF_BYTES

README_PATH = "/documents/Other"
PRIVATE = (None, None, False)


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

    def write_article(self, corpus: Corpus, text: str = "# About"):
        assert CorpusService.update_description(self.user, corpus, text).ok
        refresh_description_cache_for_corpus(corpus.pk)

    def file_readme(self):
        """File the article of another corpus as an ordinary document in a folder.

        The article of the source, if it has one, gets a thread and a value too.
        """
        readme = Document.objects.create(
            title=CAML_ARTICLE_TITLE,
            creator=self.user,
            file_type=MARKDOWN_MIME_TYPE,
            pdf_file_hash="f" * 64,
            txt_extract_file=ContentFile(b"# Other matter", "other.md"),
            pdf_file=ContentFile(b"# Other matter", "other.md"),
        )
        folder = CorpusFolder.objects.create(
            name="Folder of the readme", corpus=self.source, creator=self.user
        )
        article = DocumentPath.objects.live(
            corpus=self.source, path=CAML_ARTICLE_TITLE
        ).first()
        filed, _, _ = self.source.add_document(
            document=readme, user=self.user, path=README_PATH, folder=folder
        )
        about = {"readme": filed}
        if article is not None:
            about["article"] = article.document
        for name, document in about.items():
            MetadataService.set_value(self.user, document, self.column, name)
            Conversation.objects.create(
                title=f"About the {name}",
                creator=self.user,
                is_public=True,
                conversation_type="thread",
                chat_with_corpus=self.source,
                chat_with_document=document,
            )

    @staticmethod
    def order_articles(data: dict[str, Any], readme_last: bool):
        """Put the ordinary document after the article of the archive, or before it."""
        data["annotated_docs"] = dict(
            sorted(
                data["annotated_docs"].items(),
                key=lambda row: (row[1]["pdf_file_hash"] == "f" * 64) is readme_last,
            )
        )

    def make_target(self) -> Corpus:
        """A corpus with an article of its own and a description that differs from it."""
        target = Corpus.objects.create(title="Target", creator=self.user)
        self.write_article(target, "# Target")
        Corpus.objects.filter(pk=target.pk).update(description="Leases of 2026")
        return target

    def assert_own_article(self, target: Corpus):
        """The target has the article and the description that it had before."""
        article = DocumentPath.objects.live(corpus=target).get(path=CAML_ARTICLE_TITLE)
        self.assertEqual(article.document.txt_extract_file.read(), b"# Target")
        self.assertEqual(article.version_number, 1)
        target.refresh_from_db()
        self.assertEqual(target.description, "Leases of 2026")
        self.assertEqual(target.readme_caml_document_id, article.document_id)

    def article_of(self, corpus: Corpus) -> bytes | None:
        """What the front page and the article editor show."""
        articles = CorpusDocumentService.get_corpus_caml_articles(self.user, corpus)
        article = articles.first()
        return article and article.txt_extract_file.read()

    def readmes(self, corpus: Corpus) -> dict[str, tuple[Any, ...]]:
        """Text, folder and values of what is titled like an article, by its path."""
        paths = DocumentPath.objects.live(
            corpus=corpus, document__title=CAML_ARTICLE_TITLE
        ).select_related("document", "folder")
        return {
            path.path: (
                path.document.txt_extract_file.read(),
                path.folder and path.folder.name,
                [
                    cell.data["value"]
                    for cell in Datacell.objects.filter(document=path.document)
                ],
            )
            for path in paths
        }

    def assert_only_the_article_left_out(self, target: Corpus):
        self.assert_own_article(target)
        self.assertEqual(
            self.readmes(target),
            {
                CAML_ARTICLE_TITLE: (b"# Target", None, []),
                README_PATH: (b"# Other matter", "Folder of the readme", ["readme"]),
            },
        )
        threads = self.threads(target)
        self.assertNotIn("About the article", threads)
        self.assertEqual(
            threads["About the readme"], ("Target", CAML_ARTICLE_TITLE, True)
        )
        about = Conversation.objects.get(
            title="About the readme", chat_with_corpus=target
        ).chat_with_document
        self.assertEqual(
            DocumentPath.objects.live(corpus=target).get(document=about).path,
            README_PATH,
        )
        for title in ("Lease", "Offer", "Will"):
            self.assertEqual(threads[f"About {title}"], ("Target", title, True))
            self.assertEqual(self.values(target)[title], title)
            self.assertEqual(self.folders(target)[title], f"Folder of {title}")

    def assert_all_left_out(self, target: Corpus, **threads: tuple[Any, ...]):
        """Nothing that can be the article is in the target, or public without it."""
        self.assert_own_article(target)
        self.assertEqual(
            self.readmes(target), {CAML_ARTICLE_TITLE: (b"# Target", None, [])}
        )
        imported = self.threads(target)
        self.assertEqual(
            {
                name: imported[f"About the {name}"]
                for name in ("article", "readme")
                if f"About the {name}" in imported
            },
            threads,
        )
        self.assertEqual(imported["About Will"], ("Target", "Will", True))
        self.assertEqual(self.values(target)["Will"], "Will")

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

    def test_an_article_before_a_document_with_its_title(self):
        """A corpus with an article leaves out the one of the archive and nothing else."""
        self.write_article(self.source)
        self.file_readme()
        target = self.make_target()
        self.import_with(lambda data: self.order_articles(data, True), target)
        self.assert_only_the_article_left_out(target)

    def test_an_article_after_a_document_with_its_title(self):
        self.write_article(self.source)
        self.file_readme()
        target = self.make_target()
        self.import_with(lambda data: self.order_articles(data, False), target)
        self.assert_only_the_article_left_out(target)

    def test_the_front_page_after_the_article_is_edited(self):
        """A version is newer than the imported document, but it is at the same path."""
        self.write_article(self.source)
        self.file_readme()
        target = self.make_target()
        self.import_with(lambda data: None, target)
        self.assertEqual(self.article_of(target), b"# Target")
        self.write_article(target, "# Target, edited")
        self.assertEqual(self.article_of(target), b"# Target, edited")
        self.assertIn(README_PATH, self.readmes(target))

    def test_an_archive_with_the_article_where_the_editor_used_to_save_it(self):
        """It was the front page of the archived corpus, so it is that of the new one."""
        self.write_article(self.source)
        self.file_readme()
        for former in FORMER_CAML_ARTICLE_PATHS:
            with self.subTest(former=former):

                def move(data, former=former):
                    for path in data["document_paths"]:
                        if path["path"] == CAML_ARTICLE_TITLE:
                            path["path"] = former

                corpus = self.import_with(move)
                self.assertEqual(self.article_of(corpus), b"# About")
                self.assertEqual(
                    set(self.readmes(corpus)), {CAML_ARTICLE_TITLE, README_PATH}
                )
                corpus.refresh_from_db()
                self.assertEqual(corpus.description, "About")

    def test_an_article_where_the_editor_used_to_save_it_with_the_hash_of_a_document(
        self,
    ):
        """Its reference is unclear, but no other document can be the article."""
        self.write_article(self.source)

        def move(data):
            for path in data["document_paths"]:
                if path["path"] == CAML_ARTICLE_TITLE:
                    path["path"] = FORMER_CAML_ARTICLE_PATHS[0]
            self.give_hash(data, "Lease", CAML_ARTICLE_TITLE)

        corpus = self.import_with(move)
        self.assert_unclear(corpus, "Lease")
        self.assertEqual(self.article_of(corpus), b"# About")

    def test_two_documents_where_the_article_used_to_be(self):
        """The front page was the one that was added first, whatever their order."""
        self.write_article(self.source)
        self.file_readme()
        for first, expected in (
            (CAML_ARTICLE_TITLE, b"# About"),
            (README_PATH, b"# Other matter"),
        ):
            with self.subTest(first=first):

                def move(data, first=first):
                    places = dict(
                        zip(
                            (CAML_ARTICLE_TITLE, README_PATH), FORMER_CAML_ARTICLE_PATHS
                        )
                    )
                    for path in data["document_paths"]:
                        if path["path"] in places:
                            year = 2025 if path["path"] == first else 2026
                            path["created"] = f"{year}-01-01T00:00:00+00:00"
                            path["path"] = places[path["path"]]
                            path["folder_path"] = None

                self.assertEqual(self.article_of(self.import_with(move)), expected)

    def test_an_article_that_somebody_renamed(self):
        """Its path makes it the article, so a corpus with a description leaves it out."""
        self.write_article(self.source)
        Document.objects.filter(
            path_records__corpus=self.source, path_records__path=CAML_ARTICLE_TITLE
        ).update(title="Overview")
        described = Corpus.objects.create(
            title="Target", description="Leases of 2026", creator=self.user
        )
        for target in (described, self.make_target()):
            before = self.article_of(target)
            self.import_with(lambda data: None, target)
            self.assertEqual(self.article_of(target), before)
            self.assertNotIn("Overview", self.folders(target))
        self.assertEqual(
            self.article_of(self.import_with(lambda data: None)), b"# About"
        )

    def test_an_article_without_a_path_becomes_that_of_a_new_corpus(self):
        self.write_article(self.source)
        corpus = self.import_with(lambda data: data.pop("document_paths"))
        self.assertEqual(self.article_of(corpus), b"# About")
        corpus.refresh_from_db()
        self.assertEqual(corpus.description, "About")

    def test_a_document_where_the_editor_used_to_save_the_article(self):
        """A corpus with an article gets it as an ordinary document, not instead."""
        self.write_article(self.source)
        target = self.make_target()

        def move(data):
            for path in data["document_paths"]:
                if path["path"] == CAML_ARTICLE_TITLE:
                    path["path"] = FORMER_CAML_ARTICLE_PATHS[0]

        self.import_with(move, target)
        self.assert_own_article(target)
        self.assertEqual(
            self.readmes(target)[FORMER_CAML_ARTICLE_PATHS[0]], (b"# About", None, [])
        )

    def test_an_article_and_a_document_with_its_title_that_are_parsed_again(self):
        self.write_article(self.source)
        self.file_readme()
        target = self.make_target()
        self.import_with(
            lambda data: self.order_articles(data, False), target, reingest=True
        )
        self.assert_only_the_article_left_out(target)

    def test_a_document_with_the_canonical_key_of_the_own_article(self):
        """An import versions the document that has its key, but never the article."""
        self.write_article(self.source)
        self.file_readme()
        Document.objects.filter(
            path_records__corpus=self.source, path_records__path=README_PATH
        ).update(custom_meta={"canonical_key": "usc:1"})
        for reingest in (False, True):
            with self.subTest(reingest=reingest):
                Conversation.objects.exclude(chat_with_corpus=self.source).delete()
                target = self.make_target()
                Document.objects.filter(path_records__corpus=target).update(
                    custom_meta={"canonical_key": "usc:1"}
                )
                self.import_with(lambda data: None, target, reingest=reingest)
                self.assert_only_the_article_left_out(target)

    def test_an_article_and_a_document_with_the_same_text(self):
        """Two generated ones can be alike. An archive then names them by their files."""
        self.write_article(self.source)
        self.file_readme()
        Document.objects.filter(
            path_records__corpus=self.source, title=CAML_ARTICLE_TITLE
        ).update(pdf_file_hash="f" * 64)
        target = self.make_target()
        self.import_with(lambda data: None, target)
        self.assert_only_the_article_left_out(target)

    def test_a_document_with_the_title_of_an_article_that_is_missing(self):
        """The archived corpus has no article, so the document cannot be it."""
        self.file_readme()
        target = self.make_target()
        self.import_with(lambda data: None, target)
        self.assert_only_the_article_left_out(target)

    def test_an_article_with_the_hash_of_a_document_with_its_title(self):
        """Either can be the article, so both stay out. Their threads are private."""
        self.write_article(self.source)
        self.file_readme()
        for readme_last in (True, False):
            with self.subTest(readme_last=readme_last):

                def share_a_hash(data, readme_last=readme_last):
                    self.order_articles(data, readme_last)
                    self.give_hash(data, CAML_ARTICLE_TITLE)

                Conversation.objects.exclude(chat_with_corpus=self.source).delete()
                target = self.make_target()
                self.import_with(share_a_hash, target)
                self.assert_all_left_out(target, article=PRIVATE, readme=PRIVATE)

    def test_an_article_that_no_path_tells_apart(self):
        self.write_article(self.source)
        self.file_readme()

        def lose_the_path(data):
            data["document_paths"] = [
                path
                for path in data["document_paths"]
                if path["path"] != CAML_ARTICLE_TITLE
            ]

        def name_nothing(data):
            for path in data["document_paths"]:
                if path["path"] == CAML_ARTICLE_TITLE:
                    path["document_ref"] = "b" * 64

        def delete_the_article(data):
            for path in data["document_paths"]:
                if path["path"] == CAML_ARTICLE_TITLE:
                    path["is_deleted"] = True

        for edit in (
            lambda data: data.pop("document_paths"),
            lose_the_path,
            name_nothing,
            delete_the_article,
        ):
            with self.subTest(edit=edit.__name__):
                Conversation.objects.exclude(chat_with_corpus=self.source).delete()
                target = self.make_target()
                self.import_with(edit, target)
                self.assert_all_left_out(target)

    def test_an_archive_of_the_first_version_has_no_paths(self):
        self.write_article(self.source)
        self.file_readme()

        def make_older(data):
            data["version"] = "1.0"
            del data["document_paths"]

        target = self.make_target()
        self.import_with(make_older, target)
        self.assert_own_article(target)
        self.assertEqual(set(self.readmes(target)), {CAML_ARTICLE_TITLE})
        self.assertEqual(self.threads(target), {})

    def test_an_article_that_an_older_archive_lost(self):
        """What is left has its title, but must not take its place."""
        self.write_article(self.source)
        self.file_readme()

        def lose_the_article(data):
            documents = data["annotated_docs"]
            (article,) = (
                name
                for name, document in documents.items()
                if document["title"] == CAML_ARTICLE_TITLE
                and document["pdf_file_hash"] != "f" * 64
            )
            self.give_hash(data, CAML_ARTICLE_TITLE)
            del documents[article]

        target = self.make_target()
        self.import_with(lose_the_article, target)
        self.assert_all_left_out(target, article=PRIVATE, readme=PRIVATE)

    def test_a_corpus_with_a_description_but_no_article(self):
        """It keeps its description and stays without an article."""
        self.write_article(self.source)
        self.file_readme()
        target = Corpus.objects.create(
            title="Target", description="Leases of 2026", creator=self.user
        )
        self.import_with(lambda data: None, target)
        self.assertEqual(
            self.readmes(target),
            {README_PATH: (b"# Other matter", "Folder of the readme", ["readme"])},
        )
        self.assertIsNone(self.article_of(target))
        target.refresh_from_db()
        self.assertEqual(target.description, "Leases of 2026")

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

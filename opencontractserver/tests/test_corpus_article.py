"""The article of a corpus: what its front page shows and what its editor saves."""

import base64
from importlib import import_module
from typing import Any

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.db import connection
from django.test import TestCase

from opencontractserver.constants.document_processing import (
    CAML_ARTICLE_TITLE,
    FORMER_CAML_ARTICLE_PATHS,
    MARKDOWN_MIME_TYPE,
)
from opencontractserver.corpuses.models import Corpus, CorpusFolder
from opencontractserver.corpuses.services import (
    CorpusDocumentService,
    CorpusService,
    DocumentLifecycleService,
    FolderDocumentService,
)
from opencontractserver.document_imports.services import import_document_for_user
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.llms.tools.core_tools.descriptions import (
    get_corpus_description,
)
from opencontractserver.tests.document_history import restore_document
from opencontractserver.tests.helpers import execute_as
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

# As the frontend does it: ``GET_CORPUS_ARTICLE`` and ``CamlArticleEditor.tsx``.
FRONT_PAGE = """
query GetCorpusArticle($corpusId: ID!) {
  corpus(id: $corpusId) {
    description
    readmeCamlDocument { id title txtExtractFile modified creator { id slug email } }
  }
}
"""
SAVE = """
mutation($file: String!, $corpusId: ID, $folderId: ID, $filename: String!) {
  uploadDocument(
    base64FileString: $file
    filename: $filename
    title: $filename
    description: "Corpus article (CAML format)"
    customMeta: {}
    makePublic: false
    addToCorpusId: $corpusId
    addToFolderId: $folderId
  ) { ok message document { id } }
}
"""


class ArticleTestCase(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.owner = users.create_user("owner", is_usage_capped=False)
        self.editor = users.create_user("editor", is_usage_capped=False)
        self.corpus = Corpus.objects.create(title="Leases", creator=self.owner)
        set_permissions_for_obj_to_user(
            self.editor, self.corpus, [P.READ, P.CREATE, P.UPDATE]
        )

    def write_article(self, text: str = "# Leases"):
        with self.captureOnCommitCallbacks(execute=True):
            result = CorpusService.update_description(self.owner, self.corpus, text)
        assert result.ok, result.error

    def file(self, path: str, text: str, folder: CorpusFolder | None = None):
        """Add a document with the title of an article."""
        document = Document.objects.create(
            title=CAML_ARTICLE_TITLE,
            creator=self.owner,
            file_type=MARKDOWN_MIME_TYPE,
            txt_extract_file=ContentFile(text.encode(), "readme.md"),
        )
        with self.captureOnCommitCallbacks(execute=True):
            filed, _, _ = self.corpus.add_document(
                document=document, user=self.owner, path=path, folder=folder
            )
        return filed

    def save(self, text: str, user=None, folder=None, filename=CAML_ARTICLE_TITLE):
        """Save the article in its editor, or upload a file in the same way."""
        with self.captureOnCommitCallbacks(execute=True):
            return execute_as(
                user or self.owner,
                SAVE,
                file=base64.b64encode(text.encode()).decode(),
                corpusId=to_global_id("CorpusType", self.corpus.pk),
                folderId=folder and to_global_id("CorpusFolderType", folder.pk),
                filename=filename,
            )["uploadDocument"]

    def front_page(self, user=None) -> str | None:
        """What the front page shows. The tools of the agents have to agree."""
        user = user or self.owner
        corpus_id = to_global_id("CorpusType", self.corpus.pk)
        shown = execute_as(user, FRONT_PAGE, corpusId=corpus_id)["corpus"]
        found = CorpusDocumentService.get_corpus_caml_articles(user, self.corpus)
        ids = [to_global_id("DocumentType", article.pk) for article in found]
        document = shown["readmeCamlDocument"]
        self.assertEqual([document["id"]] if document else [], ids)
        if document is None:
            self.assertEqual(
                get_corpus_description(self.corpus.pk, user_id=user.pk), ""
            )
            return None
        text = found.get().txt_extract_file.read().decode()
        self.assertTrue(document["txtExtractFile"])
        self.assertEqual(get_corpus_description(self.corpus.pk, user_id=user.pk), text)
        return text

    def texts(self) -> dict[str, str]:
        """What is at each path of the corpus."""
        paths = DocumentPath.objects.live(corpus=self.corpus)
        return {
            path.path: path.document.txt_extract_file.read().decode()
            for path in paths.select_related("document")
        }


class FrontPageTests(ArticleTestCase):
    def test_a_document_with_the_title_of_an_article(self):
        """Older or newer than the article, it is not the front page."""
        self.file("/documents/Older", "# Older")
        self.assertIsNone(self.front_page())
        self.write_article()
        self.file("/documents/Newer", "# Newer")
        self.assertEqual(self.front_page(), "# Leases")
        self.write_article("# Leases of 2026")
        self.assertEqual(self.front_page(), "# Leases of 2026")
        # They are contents of the corpus, which its article is not.
        self.assertEqual(self.corpus.document_count(), 2)

    def test_a_file_at_the_path_that_is_no_markdown(self):
        document = Document.objects.create(
            title="Scan", creator=self.owner, file_type="application/pdf"
        )
        _, _, path = self.corpus.add_document(document=document, user=self.owner)
        path.path = CAML_ARTICLE_TITLE
        path.save(update_fields=["path"])
        self.assertIsNone(self.front_page())

    def test_an_article_that_is_moved(self):
        """In a folder it is an ordinary document. It does not become the article again
        with the folder gone, or any document could take over the front page like that.
        """
        self.write_article()
        folder = CorpusFolder.objects.create(
            name="Old", corpus=self.corpus, creator=self.owner
        )
        article = CorpusDocumentService.get_corpus_caml_articles(
            self.owner, self.corpus
        ).get()
        for target in (folder, None):
            with self.captureOnCommitCallbacks(execute=True):
                moved, error = FolderDocumentService.move_document_to_folder(
                    self.owner, article, self.corpus, target
                )
            self.assertTrue(moved, error)
            self.assertIsNone(self.front_page())
        self.write_article("# Another one")
        self.assertEqual(self.front_page(), "# Another one")
        self.assertIn("# Leases", self.texts().values())

    def test_an_article_that_is_deleted(self):
        self.write_article()
        article = CorpusDocumentService.get_corpus_caml_articles(
            self.owner, self.corpus
        ).get()
        with self.captureOnCommitCallbacks(execute=True):
            deleted, error = DocumentLifecycleService.soft_delete_document(
                self.owner, article, self.corpus
            )
        self.assertTrue(deleted, error)
        self.assertIsNone(self.front_page())

    def trash(self, path: str = CAML_ARTICLE_TITLE) -> DocumentPath:
        document = DocumentPath.objects.live(corpus=self.corpus).get(path=path).document
        with self.captureOnCommitCallbacks(execute=True):
            deleted, error = DocumentLifecycleService.soft_delete_document(
                self.owner, document, self.corpus
            )
        self.assertTrue(deleted, error)
        return DocumentPath.objects.get(
            corpus=self.corpus, document=document, is_current=True
        )

    def test_an_article_that_is_restored(self):
        self.write_article()
        trashed = self.trash()
        with self.captureOnCommitCallbacks(execute=True):
            restored, error = DocumentLifecycleService.restore_document(
                self.owner, trashed
            )
        self.assertTrue(restored, error)
        self.assertEqual(self.front_page(), "# Leases")
        self.corpus.refresh_from_db()
        self.assertEqual(self.corpus.description, "Leases")

        self.trash()
        with self.captureOnCommitCallbacks(execute=True):
            restore_document(self.corpus, CAML_ARTICLE_TITLE, self.owner)
        self.assertEqual(self.front_page(), "# Leases")

    def test_an_article_that_is_restored_beside_another_one(self):
        """The corpus has a new one by then, so the old one is an ordinary document."""
        self.write_article("# Old")
        trashed = self.trash()
        self.write_article("# New")
        restored, error = DocumentLifecycleService.restore_document(self.owner, trashed)
        self.assertTrue(restored, error)
        self.assertEqual(self.front_page(), "# New")
        self.assertEqual(
            self.texts(), {CAML_ARTICLE_TITLE: "# New", "/Readme.CAML": "# Old"}
        )


class ArticleEditorTests(ArticleTestCase):
    def test_saving_changes_the_article(self):
        """It used to add a second document that the front page never showed."""
        self.write_article()
        for text in ("# First", "# Second"):
            saved = self.save(text)
            self.assertTrue(saved["ok"], saved["message"])
            self.assertEqual(self.front_page(), text)
        self.assertEqual(self.texts(), {CAML_ARTICLE_TITLE: "# Second"})
        path = DocumentPath.objects.live(corpus=self.corpus).get()
        self.assertEqual(path.version_number, 3)
        self.corpus.refresh_from_db()
        self.assertEqual(self.corpus.description, "Second")

    def test_saving_the_first_article(self):
        """An editor of the corpus may do that, as for any upload."""
        self.assertTrue(self.save("# First", self.editor)["ok"])
        self.assertEqual(self.front_page(), "# First")
        self.assertEqual(self.front_page(self.editor), "# First")

    def test_saving_beside_a_document_with_the_same_title(self):
        """The editor shows the article, so it must not save the text elsewhere."""
        former = FORMER_CAML_ARTICLE_PATHS[0]
        self.file(former, "# Other matter")
        self.write_article()
        self.assertTrue(self.save("# Changed")["ok"])
        self.assertEqual(
            self.texts(), {former: "# Other matter", CAML_ARTICLE_TITLE: "# Changed"}
        )

    def test_an_article_that_the_user_may_not_replace(self):
        self.write_article()
        saved = self.save("# Mine", self.editor)
        self.assertFalse(saved["ok"])
        self.assertIn("permission", saved["message"])
        self.assertEqual(self.texts(), {CAML_ARTICLE_TITLE: "# Leases"})
        article = DocumentPath.objects.live(corpus=self.corpus).get().document
        set_permissions_for_obj_to_user(self.editor, article, [P.READ, P.UPDATE])
        self.assertTrue(self.save("# Mine", self.editor)["ok"])
        self.assertEqual(self.front_page(), "# Mine")

    def test_other_uploads_do_not_replace_the_article(self):
        self.write_article()
        folder = CorpusFolder.objects.create(
            name="Other matter", corpus=self.corpus, creator=self.owner
        )
        self.assertTrue(self.save("# In a folder", folder=folder)["ok"])
        self.assertTrue(self.save("# Another file", filename="Notes.md")["ok"])
        content: dict[str, Any] = {
            "file_bytes": b"# Titled",
            "filename": CAML_ARTICLE_TITLE,
            "description": "",
        }
        renamed = import_document_for_user(
            user=self.owner,
            title="About other leases",
            add_to_corpus_id=self.corpus.pk,
            **content,
        )
        self.assertIsNone(renamed.error)
        # Without a corpus it goes to the personal one, whose article nobody named.
        personal = Corpus.get_or_create_personal_corpus(self.owner)
        mine = import_document_for_user(
            user=self.owner, title=CAML_ARTICLE_TITLE, **content
        )
        self.assertIsNone(mine.error)
        self.assertFalse(
            DocumentPath.objects.live(corpus=personal, path=CAML_ARTICLE_TITLE)
            .filter(document=mine.document)
            .exists()
        )
        self.assertEqual(self.front_page(), "# Leases")
        self.assertEqual(self.corpus.document_count(), 3)


class ArticleMigrationTests(ArticleTestCase):
    def migrate(self):
        migration = import_module(
            "opencontractserver.corpuses.migrations.0065_move_articles_to_their_path"
        )
        migration.move_articles(apps, connection.schema_editor())
        self.corpus.refresh_from_db()

    def test_an_article_from_the_editor_stays_the_front_page(self):
        for former in FORMER_CAML_ARTICLE_PATHS:
            with self.subTest(former=former):
                self.corpus = Corpus.objects.create(
                    title="Leases", description="Short", creator=self.owner
                )
                self.file(former, "# From the editor")
                self.assertIsNone(self.front_page())
                self.migrate()
                self.assertEqual(self.front_page(), "# From the editor")
                self.assertEqual(self.corpus.description, "Short")
                self.migrate()  # Changes nothing the second time.
                self.assertEqual(
                    self.texts(), {CAML_ARTICLE_TITLE: "# From the editor"}
                )
                self.assertTrue(self.save("# Next")["ok"])
                self.assertEqual(self.texts(), {CAML_ARTICLE_TITLE: "# Next"})

    def test_the_one_that_was_shown_is_moved(self):
        """That was the one that was added first."""
        for path in FORMER_CAML_ARTICLE_PATHS:
            self.file(path, path)
        self.migrate()
        self.assertEqual(self.front_page(), FORMER_CAML_ARTICLE_PATHS[0])
        self.assertIn(FORMER_CAML_ARTICLE_PATHS[1], self.texts())

    def test_what_is_not_moved(self):
        """A corpus with an article keeps it, and a document in a folder is no article."""
        self.write_article()
        self.file(FORMER_CAML_ARTICLE_PATHS[0], "# Lost edit")
        before = self.texts()
        self.migrate()
        self.assertEqual(self.texts(), before)
        self.assertEqual(self.front_page(), "# Leases")

        self.corpus = Corpus.objects.create(title="Offers", creator=self.owner)
        folder = CorpusFolder.objects.create(
            name="Other matter", corpus=self.corpus, creator=self.owner
        )
        self.file(FORMER_CAML_ARTICLE_PATHS[0], "# Other matter", folder)
        self.migrate()
        self.assertIsNone(self.front_page())

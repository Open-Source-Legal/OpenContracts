- **What is saved in the article editor is shown again**
  (`opencontractserver/document_imports/services.py::_article_path`). In a corpus that already
  had an article, which is almost every one, the editor added a second document at
  `/documents/Readme.CAML`, and the front page went on showing the old text. An upload of
  `Readme.CAML` to a corpus, without a folder, is now the next version of its article, and its
  description follows. As for any upload, only somebody who may change the document that is
  replaced can do that (`shared/services/authorization/corpuses.py::can_replace_document`).
  For anyone else the editor now reports an error.
- **The article of a corpus is told apart by its path, not by its title**
  (`corpuses/models.py::CAML_ARTICLE_DOCUMENT_PATH_Q`). With another document titled
  `Readme.CAML` in the corpus, the front page, the article editor and the tools of the agents
  could take that one after the next edit of the article, and an edit then overwrote the
  article with its text. Such a document now opens in the viewer, and counts as a document of
  the corpus. The frontend asks for `corpus.readmeCamlDocument`
  (`frontend/src/hooks/useCorpusArticle.ts`), which now respects ethical walls.
- **Upgrading:** the migration `corpuses.0065_move_articles_to_their_path` moves the article
  of a corpus that has only one from the editor, so its front page stays. In other corpora,
  edits that were never shown are still there as documents titled `Readme.CAML`. Nothing
  copies them into the article: open one to compare, and paste it into the editor if it is
  the text that you want. An article that somebody moves into a folder is an ordinary document.

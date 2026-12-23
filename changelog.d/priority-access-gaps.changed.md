- Moving documents from a corpus to the trash takes DELETE on the corpus, for one
  document or several, as emptying the corpus already did. UPDATE used to be
  enough. The "Remove" buttons appear only for users with DELETE
  (`corpuses/services/corpus_documents.py`).
- The built-in enrichment and crawl analyzers are public. Migration
  `analyzer/0024` publishes the rows that were created private to whoever ran
  them first. To switch one off for everybody, disable it: a disabled analyzer
  cannot be started, corpus actions that use it are skipped and logged, and
  intelligence setup leaves it out. Such an action can still be switched off.

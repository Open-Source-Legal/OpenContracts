- **The audit trail records the hidden objects that a write names.** `linkDocumentsToCorpus`,
  `removeDocumentsFromCorpus`, `addDocsToExtract`, `removeDocsFromExtract`,
  `moveDocumentsToFolder`, `createCorpusGroup`, `updateCorpusGroup`, `updateArtifact`,
  `setArtifactImage` and `updateDocumentSummary` left no `write_refused` entry for the ID
  of an object that the person cannot see, and neither did the folder that something is
  put into. They now go through `log_unseen` or `log_attempt`
  (`opencontractserver/shared/services/authorization/__init__.py`). Answers do not change,
  and a hidden object still costs the same queries as a missing one.

- **The audit trail records the hidden objects that a write names.** Many mutations left no
  `write_refused` entry for the ID of an object that the person cannot see, whether they
  failed or left it out: batches such as `linkDocumentsToCorpus`, `addDocsToExtract` and
  `moveDocumentsToFolder`, and single writes such as `updateArtifact`, `addAnnotation`,
  `createExtract` and an upload into a folder. They now go through `log_unseen` or
  `log_attempt` (`opencontractserver/shared/services/authorization/__init__.py`). Answers
  do not change, and what is looked up for the record is looked up after the answer.

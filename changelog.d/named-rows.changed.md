- **Mutations look up what they name by the rules for that object.** `awardBadge` gives a badge to people whose
  profile the awarder can open, and to everyone with whom the corpus of the badge is shared
  (`UserService.get_award_recipients`). `createCorpusAccessToken` finds the worker accounts that its caller can
  list. An archive uploaded without a corpus follows the same checks as one that names the personal corpus.
- `createCorpus`, `updateCorpus`, `forkCorpus` and `reEmbedCorpus` accept the embedders that are installed and
  enabled in the pipeline settings (`CorpusService.embedder_error`). A corpus imported with another one gets the
  default.
- `notes(annotationId:)`, the quotes in `NotificationType.data`, `DocumentRelationshipType.data` and the
  annotation coverage of the readiness API follow the rules for the rows they are about. An edit of a
  relationship keeps the key by which the enrichment finds it (`DocumentRelationshipService.edited_data`).

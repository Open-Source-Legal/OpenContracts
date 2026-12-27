- **Ways around the permission rules are closed.** The rules did not change; these places
  did not ask them (`tests/permissioning/test_side_doors.py`).
  - Metadata queries and mutations no longer read, overwrite or delete the cells of an
    extract that uses the metadata schema
    (`extracts/services/metadata.py::MetadataService.values`). `deleteMetadataColumn`
    refuses while an extract has results for the field, because they would go with it.
  - Tracebacks and logs are only for whoever the row belongs to and for site
    administrators (`config/graphql/core/permissions.py::resolve_diagnostics`):
    `DatacellType.llmCallLog` and `stacktrace` are null for others, and
    `processingErrorTraceback` of a document and `errorTraceback` of a corpus action are
    empty.
  - `bootstrap_authority_corpus`, the authority crawler and authority packs publish
    through `CorpusVisibilityService.publish_documents`. A creator who may not publish the
    corpus, or not show its label set, gets an error before any document is written. If
    they lose that right meanwhile, the corpus stays private. Only the corpus and its
    documents become public.
  - Private analyzers, schemas, label sets and documents: the filters of `analyses`,
    `corpuses` and corpus actions, `createdWithAnalyzerId` and `appliedAnalyzerIds` only
    match what the caller can read. The agent tools `list_recent_extracts` and
    `list_recent_analyses` leave out such names and count only readable documents. The
    notice that an extract is complete names its schema only if its recipient can read it.
  - The agent tools `get_thread_context` and `get_message_content` name a thread, its
    corpus and its document only if the user of the agent can read them.
  - Publishing a corpus no longer notifies the creator of a document who is behind an
    ethical wall.
  - A label behind an ethical wall is left out of label lists in GraphQL and MCP, analyzer
    manifests and `smartLabelSearchOrCreate`. Agents and imports cannot use it by name
    (`authorization/corpuses.py::unavailable_labels`).
  - Exports and forks leave out unused labels that the exporter cannot see: those behind
    an ethical wall, and those of a label set that they cannot read
    (`authorization/labels.py::offered_labels`). Labels on exported rows stay.
  - `communityStats` checks cached badges again before it shows them.
  - Assignments could be filtered by the email address of a colleague.

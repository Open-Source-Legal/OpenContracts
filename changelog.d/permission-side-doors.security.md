- **Ten ways around the permission rules are closed.** The rules did not change; these
  places did not ask them (`tests/permissioning/test_side_doors.py`).
  - Metadata queries and mutations no longer read, overwrite or delete the cells of an
    extract that uses the metadata schema
    (`extracts/services/metadata.py::MetadataService.values`).
  - `DatacellType.llmCallLog` and `stacktrace` are null except for whoever ran the
    extract and site administrators, as for analyses.
  - `bootstrap_authority_corpus`, the authority crawler and authority packs publish
    through `CorpusVisibilityService`. A creator who may not publish the corpus, or not
    show its label set, now gets an error before any document is written.
  - Private analyzers and schemas: `analyses(searchText:, analyzer_TaskName_In:)`,
    `createdWithAnalyzerId` and `appliedAnalyzerIds` only match analyzers that the caller
    can read. The agent tools `list_recent_extracts` and `list_recent_analyses` leave out
    names that the caller cannot open.
  - The agent tool `get_thread_context` names the corpus and document of a thread only if
    the user of the agent can read them.
  - Publishing a corpus no longer notifies the creator of a document who is behind an
    ethical wall.
  - Label lists in GraphQL and MCP, `smartLabelSearchOrCreate` and exports leave out
    labels behind an ethical wall (`authorization/labels.py::unscreened_labels`).
  - `communityStats` checks cached badges again before it shows them.

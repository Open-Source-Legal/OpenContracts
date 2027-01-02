# CorpusAction System in OpenContracts

The CorpusAction system in OpenContracts runs work when documents are added to a corpus, and when threads or messages are posted in it. This system is designed to be flexible, allowing for different types of actions to be triggered based on configuration.

> **Note on Document-Corpus Relationships**: The `DocumentPath` model (defined in [`opencontractserver/documents/models.py`](../../opencontractserver/documents/models.py)) is the **source of truth** for tracking where documents live within corpuses. It implements the Path Tree from the dual-tree versioning architecture and tracks lifecycle events (import, update, move, delete, restore). See [`docs/architecture/document_versioning.md`](./document_versioning.md) for the full architecture.

## Action Types

Users have three options for registering actions to run automatically on documents:

1. **Fieldset-based Extractions** - Run data extraction using configured fieldsets and columns
2. **Analyzer-based Analyses** - Execute analyses using task-based or Gremlin-hosted analyzers
3. **Agent-based Actions** - Invoke AI agents with pre-authorized tools for intelligent document processing

## Deferred Action Architecture

**Important**: Corpus actions only run after documents are fully processed (parsed, thumbnailed, embedded). This is achieved through an event-driven architecture:

1. When a document is **added to a corpus** (via `Corpus.add_document()` or `import_document()`):
   - If document is **ready** (`backend_lock=False`): trigger actions immediately
   - If document is **processing** (`backend_lock=True`): skip it (handled later)

2. When document **processing completes** (`set_doc_lock_state(locked=False)`):
   - Query `DocumentPath` for all corpuses the document belongs to
   - Trigger ADD_DOCUMENT actions for each corpus

This ensures agent tools like `load_document_text` have access to fully parsed content.

## Action Execution Overview

The following flowchart illustrates the complete CorpusAction system:

```mermaid
graph TD
    A[Document Added to Corpus] -->|Via add_document / import_document| B{Check backend_lock}
    B -->|locked=True| D[Skip - Document Processing]
    B -->|locked=False| E[Process Corpus Action]

    D --> F[Parsing Pipeline]
    F --> G[set_doc_lock_state]
    G -->|locked=False| H[Query DocumentPath for Corpuses]
    H --> E

    E --> J{Check CorpusAction Type}
    J -->|Fieldset| K[Run Extract]
    J -->|Analyzer| L[Run Analysis]
    J -->|Agent Config| M[Run Agent Action]

    K --> N[Create Datacells]
    L --> O[Create Analysis Record]
    M --> P[Create AgentActionResult]
```

## Key Components

1. **`CorpusAction`** (`opencontractserver/corpuses/models.py::CorpusAction`) has the corpus, the
   trigger, and what to do: fill a `fieldset`, run an `analyzer`, or have an agent follow
   `task_instructions`. An agent action can name an `agent_config`, and lists in
   `pre_authorized_tools` which tools may run without approval. The constraint
   `valid_action_type_configuration` refuses other combinations.

2. **`CorpusActionTrigger`** (same file) has the triggers:
   - `ADD_DOCUMENT` fires for a new document, and for a new version of one.
   - `EDIT_DOCUMENT` can be chosen, but nothing fires it yet.
   - `NEW_THREAD` and `NEW_MESSAGE` fire for discussions in the corpus, and only for agent
     actions (`opencontractserver/corpuses/signals.py`).
   - `MANUAL_BATCH` marks a batch run that somebody started by hand. No action can be set to it.

3. **Direct trigger points** for documents (no signals):
   - `Corpus.add_document()` triggers actions if the document is ready (`backend_lock=False`)
   - `import_document()` does the same
   - `set_doc_lock_state()` triggers them when the processing of a document completes

4. **`CorpusActionExecution`** (same file) records each run, whatever kind of action it is.

5. **Celery tasks** do the work.

## Process Flow

### 1. Document Addition with Direct Triggering

`opencontractserver/corpuses/models.py::Corpus.add_document` queues `process_corpus_action` once
the new `DocumentPath` is committed, if the document is ready. It runs the actions as the user
who adds the document. For a locked document it leaves that to `set_doc_lock_state`.

### 2. Processing Complete (Deferred Actions)

When document parsing finishes, `opencontractserver/tasks/doc_tasks.py::set_doc_lock_state` queues `process_corpus_action` once for each corpus the document has a live `DocumentPath` in. Like the immediate trigger above, it runs the actions as the user who put the document in that corpus (the path's `creator`), never as the corpus owner. Each action checks that user's own access: a fieldset action skips documents they cannot read. Adding cells to the action's shared extract gives nobody access to it.

### 3. Action Processing

`opencontractserver/tasks/corpus_tasks.py::process_corpus_action` takes the actions of the corpus
that are switched on and match the trigger, and those that run on all corpuses. It leaves out an
action whose installer may no longer run it
(`opencontractserver/shared/services/authorization/corpus_actions.py::triggered_actions`). Each
document gets a `CorpusActionExecution`. Then:

- **Fieldset**: the cells go into one extract that the action keeps filling in this corpus.
  Documents that the runner cannot read get no cells and a `SKIPPED` execution.
- **Analyzer**: `process_analyzer` creates an analysis. It runs the analyzer's task
  (`task_name`), or sends the documents to its Gremlin host.
- **Agent**: `opencontractserver/tasks/agent_tasks.py::run_agent_corpus_action` runs once for each
  document.

## Behavior Matrix

| Scenario | add_document/import_document | set_doc_lock_state |
|----------|------------------------------|-------------------|
| New doc uploaded to corpus | Skipped (locked) | Triggers actions via DocumentPath |
| Existing processed doc added | Triggers immediately | N/A (already unlocked) |
| Doc in multiple corpuses | N/A | Triggers for ALL corpuses via DocumentPath |
| Doc not in any corpus | N/A | No action |

## Creating Corpus Actions

With `createCorpusAction`, or in the settings of a corpus. See
[Using Corpus Actions](../corpus_actions/intro_to_corpus_actions.md#via-api) for examples of each
kind, the arguments and the permissions.

## Related Documentation

- [Using Corpus Actions (User Guide)](../corpus_actions/intro_to_corpus_actions.md)
- [Agent-Based Corpus Actions Design](./agent_corpus_actions_design.md)
- [Pipeline Overview](../pipelines/pipeline_overview.md)
- [LLM Framework](./llms/README.md)

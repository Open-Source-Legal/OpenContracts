# Extracting Structured Data from Documents

> **Last Updated: 2026-01-09**

## Overview

OpenContracts transforms any collection of documents into a **spreadsheet-like data grid**. You define *what* to extract via a **Fieldset**, and the system:

1. Fans out work across documents and columns using Celery
2. Runs each cell through **Tabula Razer**
3. Enforces constraints through intelligent prompting
4. Parses results into Python primitives or Pydantic models with guaranteed type safety

Everything is orchestrated by two Celery tasks:
- **`run_extract`** – creates individual cells and queues work
- **`doc_extract_query_task`** – calls the shared per-cell engine and saves its result

> **Shared core.** Prompt assembly, output-type parsing, `failure_mode`
> classification and grounding come from
> [Tabula Razer](standalone_extraction.md), which also runs
> the same protocol outside the server against any OpenContracts-compatible API
> and writes one JSONL file per column.

> **LLM agents can also dispatch extracts.** The
> [`list_fieldsets` / `start_extract`](../architecture/llms/README.md#extract--analyzer-tools)
> agent tools wrap the same `run_extract` pipeline — letting a chat agent
> or an agent-based `CorpusAction` pick from configured Fieldsets and
> queue an extract under the standard approval gate. The tools always
> pick from existing Fieldsets; they never invent new column schemas.

## Data Models

All models are defined in [`opencontractserver/extracts/models.py`](../../opencontractserver/extracts/models.py).

### Fieldset

Groups related columns together. Each Fieldset represents a specific configuration of data fields to extract.

**Key features:**
- Defines the schema for extraction
- Can be linked to a corpus as its metadata schema
- Supports permissions for access control

### Column

Defines individual data fields to extract. Each column can be configured for either LLM-based extraction or manual entry.

**Extraction configuration:**
- **`query`** or **`match_text`**: The extraction prompt (one required for extraction columns)
- **`output_type`**: Python type as string (e.g., "str", "int", "list[str]")
- **`extract_is_list`**: Wraps the type in `List[]`
- **`must_contain_text`**: Prompt guidance for which sections to consider
- **`limit_to_label`**: Prompt guidance for which labels to consider
- **`instructions`**: Additional context for extraction

**Manual entry configuration:**
- **`is_manual_entry`**: When `True`, column is for manual metadata entry (no LLM extraction)
- **`data_type`**: Structured data type (STRING, INTEGER, DATE, BOOLEAN, CHOICE, etc.)
- **`validation_config`**: JSON configuration for field validation rules
- **`default_value`**: Default value for manual entry fields
- **`help_text`**: Help text displayed to users
- **`display_order`**: Order in which to display manual entry fields

### Extract

Represents an extraction job, containing metadata about the process.

**Usage:**
- Groups documents to process with the fieldset defining what to extract
- Tracks extraction progress and completion status
- Stores error information if extraction fails

### Datacell

Stores the result of extracting a specific column from a specific document.

**Features:**
- Stores extracted data in JSON format
- Links to source annotations (when available)
- Tracks processing status and errors
- Supports approval workflow for human review
- Captures LLM call history for debugging

## Extraction Pipeline

### Orchestration (`run_extract`)

The main orchestrator task that creates and manages extraction jobs:

```python
@shared_task
def run_extract(extract_id: Optional[str | int], user_id: str | int):
    # Creates Datacells for each document × column pair
    # Queues doc_extract_query_task for each cell
    # Uses chord to wait for completion
```

**Key operations:**
1. Creates one Datacell per document × column combination
2. Looks up the Celery task from `column.task_name`
3. Uses `chord(group(*tasks))` to wait for all cells
4. Calls `mark_extract_complete` when finished, also as the chord's error
   callback, so a cell task that raises cannot leave the extract running
   (`extract_orchestrator_tasks.py::dispatch_extract_cells`)

### Per-Cell Extraction (`doc_extract_query_task`)

The worker checks the cell creator's document and corpus access before reading
the text and annotations. It resolves the configured model and credentials,
then passes a document index, a scoped hybrid-search callback and the column
to `oc_extract.engine.extract_column`. The engine runs the model and returns
a typed value, citations, grounded spans, message history and status.

The worker saves the value and links evidence to `Datacell.sources`. A
committed null is recorded as `failure_mode=agent_committed_none` when the
document text was available. Errors and other unsuccessful outcomes retain
their diagnostic details in `Datacell.stacktrace`. A cell the creator may not
read settles as `failure_mode=permission_denied` without raising, so the
chord still finishes.

Documents enter an extract only through
`opencontractserver/extracts/services/extract_service.py::ExtractService.filter_documents_in_scope`:
for a corpus extract, documents the user can read that are live in that corpus
(`MIN(document, corpus)`); for a corpus-less one, any readable document.

### Async Task Decorator Pattern

The extraction task uses our custom decorator to handle async functions in Celery:

```python
@celery_task_with_async_to_sync()
async def doc_extract_query_task(...) -> None:
    # Async implementation
```

This decorator:
- Converts async functions to sync using `asgiref.sync.async_to_sync`
- Properly handles database connections
- Works seamlessly in test and production environments
- Avoids complex event loop management

**Testing async tasks:**
```python
from django.test import TransactionTestCase

class ExtractionTestCase(TransactionTestCase):
    def test_extraction(self):
        # Create datacell...
        doc_extract_query_task.si(datacell.id).apply()
        # Assert results...
```

## Sequence Diagram

```mermaid
sequenceDiagram
    participant U as User
    participant G as GraphQL/Admin
    participant R as run_extract
    participant Q as doc_extract_query_task
    participant A as Tabula Razer
    participant LLM as Language Model

    U->>G: Start extraction
    G->>R: Call run_extract(extract_id)
    R->>R: Create Datacells
    R->>Q: Queue task for each cell
    Q->>A: extract_column()
    A->>LLM: Vector search + extraction
    LLM-->>A: Typed response
    A-->>Q: Parsed result
    Q-->>Q: Save to Datacell.data
    Q-->>R: Task complete
    R-->>G: Extract finished
    G-->>U: Results ready
```

## Supported Output Types

`Column.output_type` is parsed by
`oc_extract.output_types.parse_output_type` in Tabula Razer
(the server's `utils/etl.py::parse_model_or_primitive`). It accepts:

- **Primitives:** `str`, `int`, `float`, `bool`.
- **Lists of primitives:** `list[str]`, `list[int]`, … Set `extract_is_list=True`
  to wrap any type in a list instead.
- **Models:** one `name: type` field per line, where each `type` is a primitive
  or a list of primitives. A `class Foo(BaseModel):` line is ignored, and
  default values are rejected.

## Constraints and Filtering

### Document Section Filtering

Use `must_contain_text` to limit extraction to specific sections:
```python
column.must_contain_text = "CONFIDENTIALITY"
# Guides the model toward sections containing this text
```

### Annotation Label Filtering

Use `limit_to_label` to extract only from specific annotation types:
```python
column.limit_to_label = "contract-term"
# Guides the model toward annotations with this label
```

### Additional Instructions

Provide extra context via `instructions`:
```python
column.instructions = "Extract as ISO 8601 date format"
```

## Error Handling

The extraction pipeline includes comprehensive error tracking:

1. **Cell-level errors**: Stored in `Datacell.stacktrace`
2. **Extract-level errors**: Stored in `Extract.error`
3. **Automatic retry**: Failed cells can be retried
4. **Partial completion**: Successful cells are saved even if others fail

## Manual Metadata Entry

Columns can be configured for manual entry instead of LLM-based extraction by setting `is_manual_entry=True`. This enables users to enter structured metadata directly.

### Supported Data Types

The `data_type` field supports: STRING, TEXT, BOOLEAN, INTEGER, FLOAT, DATE, DATETIME, URL, EMAIL, CHOICE, MULTI_CHOICE, and JSON. See `METADATA_DATA_TYPES` in the [models file](../../opencontractserver/extracts/models.py).

### Validation

Manual entry fields support validation via `validation_config`:

- **Numeric fields**: `min_value`, `max_value`
- **String fields**: `min_length`, `max_length`, `regex_pattern`
- **Choice fields**: `choices` (list of valid options)
- **Required fields**: `required: true`

Validation is enforced in `Datacell._validate_manual_entry()`.

### Constraints

Manual metadata has a unique constraint ensuring one datacell per document-column combination when `extract` is null.

## Datacell Approval Workflow

Datacells support a human review workflow for validating extracted or manually entered data.

### Approval Fields

- **`approved_by`**: User who approved the datacell value
- **`rejected_by`**: User who rejected the datacell value
- **`corrected_data`**: Stores user-corrected data when the original extraction was incorrect

### Workflow States

1. **Pending review**: Both `approved_by` and `rejected_by` are null
2. **Approved**: `approved_by` is set, value accepted as-is
3. **Rejected with correction**: `rejected_by` is set, `corrected_data` contains the fix

## LLM Call Logging

For debugging extraction issues, datacells capture the LLM conversation history.

- **`llm_call_log`**: Text field storing the complete message history from the extraction agent
- Useful for diagnosing unexpected extraction results
- Captured during `doc_extract_query_task` execution
- Shown to whoever ran the extract and to site administrators, because it repeats the prompts of the schema

## Performance Optimization

### Parallel Processing
- Extraction tasks run in parallel across Celery workers
- Each document × column combination is independent
- Scales horizontally with additional workers

### Vector Search Efficiency
- Uses pgvector for fast similarity search
- Caches embeddings for reuse
- Includes full text in the prompt only within the engine’s character budget. The task argument `max_token_length` remains reserved.

### Database Optimization
- Batch creates Datacells
- Uses select_related/prefetch_related
- Minimizes database round trips

## Configuration

### Custom Task Registration

A column's `task_name` names a Celery task in
`opencontractserver/tasks/data_extract_tasks.py`. The task gets a datacell id.
Define your own tasks in that module, see
[write your own extractors](../walkthrough/advanced/write-your-own-extractors.md).
A task from another module is not run: its cells fail, with the task name in the
stacktrace (`tasks/extract_orchestrator_tasks.py::task_for_cell`).

## Next Steps

- **Complex types**: Expand output_type to support JSON schemas
- **Multi-step extraction**: Leverage conversation history
- **Cross-document aggregation**: Use corpus agents for analysis
- **Custom models**: Allow registration of Pydantic models

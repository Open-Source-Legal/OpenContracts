# API Reference

## Django Models

**Source:** [`opencontractserver/extracts/models.py`](../../opencontractserver/extracts/models.py)

### Extraction Models

#### Fieldset

Defines a collection of fields to extract from documents.

| Field | Type | Description |
|-------|------|-------------|
| `name` | `CharField(256)` | Fieldset name |
| `description` | `TextField` | Description of purpose |
| `corpus` | `OneToOneField(Corpus)` | Optional link for metadata schemas (nullable) |

**Permissions:**
- `permission_fieldset` - Base permission
- `create_fieldset` - Create new fieldsets
- `read_fieldset` - View fieldsets
- `update_fieldset` - Modify fieldsets
- `remove_fieldset` - Delete fieldsets
- `comment_fieldset` - Comment on fieldsets
- `publish_fieldset` - Publish fieldsets

---

#### Column

Defines individual data fields within a fieldset. Supports both automated extraction and manual entry modes.

| Field | Type | Description |
|-------|------|-------------|
| **Basic Fields** | | |
| `name` | `CharField(256)` | Column name |
| `fieldset` | `ForeignKey(Fieldset)` | Parent fieldset |
| **Extraction Configuration** | | |
| `query` | `TextField` | Extraction prompt (nullable) |
| `match_text` | `TextField` | Alternative to query for text matching (nullable) |
| `must_contain_text` | `TextField` | Required text constraint (nullable) |
| `limit_to_label` | `CharField(512)` | Annotation label filter (nullable) |
| `instructions` | `TextField` | Additional extraction instructions (nullable) |
| **Output Configuration** | | |
| `output_type` | `TextField` | Python type as string (e.g., `str`, `int`, `list[str]`) |
| `extract_is_list` | `BooleanField` | Wrap output in `List[]` (default: `False`) |
| **Task Configuration** | | |
| `task_name` | `CharField(1024)` | Celery task path (default: `doc_extract_query_task`) |
| **Manual Entry Fields** | | |
| `is_manual_entry` | `BooleanField` | `True` for manual metadata, `False` for extraction (default: `False`) |
| `data_type` | `CharField(32)` | Structured data type for manual entry (see Data Types below) |
| `default_value` | `JSONField` | Default value for manual entry fields (nullable) |
| `help_text` | `TextField` | Help text to display for manual entry fields (nullable) |
| `display_order` | `IntegerField` | Order in which to display manual entry fields (default: `0`) |
| `validation_config` | `JSONField` | Validation rules for manual entry (nullable) |

**Data Types (for manual entry):**
- `STRING` - Single line text
- `TEXT` - Multi-line text
- `BOOLEAN` - True/False
- `INTEGER` - Whole numbers
- `FLOAT` - Decimal numbers
- `DATE` - Date only (YYYY-MM-DD format)
- `DATETIME` - Date and time (ISO format)
- `URL` - Web addresses
- `EMAIL` - Email addresses
- `CHOICE` - Single selection (requires `choices` in `validation_config`)
- `MULTI_CHOICE` - Multiple selections (requires `choices` in `validation_config`)
- `JSON` - JSON objects or arrays

**Validation Config Structure:**
```json
{
  "required": true,
  "choices": ["option1", "option2"],
  "min_value": 0,
  "max_value": 100,
  "min_length": 1,
  "max_length": 500,
  "regex_pattern": "^[A-Z]+"
}
```

**Permissions:**
- `permission_column` - Base permission
- `create_column` - Create new columns
- `read_column` - View columns
- `update_column` - Modify columns
- `remove_column` - Delete columns
- `comment_column` - Comment on columns
- `publish_column` - Publish columns

---

#### Extract

Represents an extraction job.

| Field | Type | Description |
|-------|------|-------------|
| `corpus` | `ForeignKey(Corpus)` | Target corpus (nullable) |
| `documents` | `ManyToManyField(Document)` | Documents to process |
| `name` | `CharField(512)` | Extract name |
| `fieldset` | `ForeignKey(Fieldset)` | Fields to extract |
| `corpus_action` | `ForeignKey(CorpusAction)` | Associated CorpusAction if triggered by automation (nullable) |
| `parent_extract` | `ForeignKey(Extract)` | The extract that this one is another iteration of (nullable) |
| `model_config` | `JSONField` | The model an iteration runs with (nullable) |
| **Status Fields** | | |
| `created` | `DateTimeField` | Creation time (auto-set) |
| `started` | `DateTimeField` | Processing start time (nullable) |
| `finished` | `DateTimeField` | Completion time (nullable) |
| `error` | `TextField` | Error message if failed (nullable) |

**Permissions:**
- `permission_extract` - Base permission
- `create_extract` - Create new extracts
- `read_extract` - View extracts
- `update_extract` - Modify extracts
- `remove_extract` - Delete extracts
- `comment_extract` - Comment on extracts
- `publish_extract` - Publish extracts

---

#### Datacell

Stores extracted data for a document/column pair. Supports both automated extraction results and manual metadata entry.

| Field | Type | Description |
|-------|------|-------------|
| **Relations** | | |
| `extract` | `ForeignKey(Extract)` | Parent extract (nullable for manual metadata) |
| `column` | `ForeignKey(Column)` | Column definition |
| `document` | `ForeignKey(Document)` | Source document |
| `sources` | `ManyToManyField(Annotation)` | Source annotations used for extraction |
| **Data Fields** | | |
| `data` | `JSONField` | Extracted or entered data (nullable) |
| `data_definition` | `TextField` | Data type description |
| `corrected_data` | `JSONField` | Human-corrected data (nullable) |
| **Status Fields** | | |
| `started` | `DateTimeField` | Processing start time (nullable) |
| `completed` | `DateTimeField` | Processing completion time (nullable) |
| `failed` | `DateTimeField` | Failure time (nullable) |
| `stacktrace` | `TextField` | Error details if failed (nullable) |
| **Approval Workflow** | | |
| `approved_by` | `ForeignKey(User)` | User who approved the cell (nullable) |
| `rejected_by` | `ForeignKey(User)` | User who rejected the cell (nullable) |
| **Debugging** | | |
| `llm_call_log` | `TextField` | Captured LLM message history for debugging extraction issues (nullable) |

**Unique Constraint:** For manual metadata (where `extract` is null), only one datacell per document/column combination is allowed.

**Permissions:**
- `permission_datacell` - Base permission
- `create_datacell` - Create new datacells
- `read_datacell` - View datacells
- `update_datacell` - Modify datacells
- `remove_datacell` - Delete datacells
- `comment_datacell` - Comment on datacells
- `publish_datacell` - Publish datacells

## Celery Tasks

`opencontractserver/tasks/extract_orchestrator_tasks.py`:

- `run_extract` checks again that the user may run the extract, creates a datacell for each document
  and column, and queues a task for each cell. Start it through `ExtractService.start`
  (`opencontractserver/extracts/services/extract_service.py`).
- `mark_extract_complete` runs after the last cell, however the cells ended. It sets
  `Extract.finished` and notifies the creator.

`opencontractserver/tasks/data_extract_tasks.py`:

- `doc_extract_query_task` fills one cell with
  [Tabula Razer](./standalone_extraction.md). A column can name another task of this module in
  `task_name`.

A cell that fails has `failed`, and a `stacktrace` that starts with its `failure_mode`. The modes are in
`oc_extract/constants.py` of Tabula Razer and in `opencontractserver/constants/extraction.py`.

## Agents and Vector Stores

- Agents: [LLM Framework](../architecture/llms/README.md)
- Searching annotations: [Vector Stores](./vector_stores.md)
- The chat over WebSocket: [WebSocket Protocol](../architecture/websocket/protocol.md). The close codes
  are in `config/websocket/middleware.py`

## GraphQL API

The [extraction tutorial](../walkthrough/advanced/extraction_tutorial.md) has an example of each
step, from a new fieldset to the results.

| Operation | What it does |
|-----------|--------------|
| `createFieldset`, `updateFieldset` | Create a fieldset, or change its name and description |
| `createColumn`, `updateColumn`, `deleteColumn` | Change its columns |
| `createExtract`, `updateExtract`, `deleteExtract` | Change an extract |
| `addDocsToExtract`, `removeDocsFromExtract` | Change which documents it has, until it is finished |
| `startExtract` | Run an extract |
| `startExtractForDoc` | Create and run an extract of one document |
| `createExtractIteration`, `compareExtracts` | Run an extract again with another model, fieldset or documents, and compare the results |
| `approveDatacell`, `rejectDatacell`, `editDatacell` | Review a cell |
| `fieldsets`, `extracts`, `datacells`, and each of them in the singular | Read them |

The mutations are in `config/graphql/extract_mutations.py`, the queries in
`config/graphql/extract_queries.py`, and the rules about who may do what in
`opencontractserver/extracts/services/extract_service.py`.

`ExtractType` has its cells as a connection, `extractedDatacells`, and as a list,
`fullDatacellList`.

## Configuration Settings

- **Model**: `doc_extract_query_task` takes the preferred model of the corpus, then the default of the
  system settings, then `DEFAULT_LLM` (`config/settings/base.py`). `_aresolve_extract_model` next to the
  task has the order.
- **Celery**: extraction runs on the default queue. `CELERY_TASK_ROUTES` in `config/settings/base.py` has
  the tasks with a queue of their own.

## Output Types

`output_type` is text. `opencontractserver/utils/etl.py::parse_model_or_primitive` reads it. The
[tutorial](../walkthrough/advanced/extraction_tutorial.md#output-types) lists what it can be.

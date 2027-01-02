# Metadata API Examples

This document shows how to use metadata fields through the GraphQL API. The models are described in
[Metadata Fields](./metadata_fields.md).

- **Columns** define the schema for metadata fields within a corpus
- **Datacells** store the actual metadata values for each document
- A **Fieldset** holds the columns. A corpus gets one with its first metadata column

### Key Concepts

- **Corpus-Level Schema**: Metadata columns are defined at the corpus level, not in labelsets
- **Manual Entry Flag**: Columns have an `isManualEntry` flag to distinguish metadata from extracted data
- **Permissions**: Whoever can read the corpus reads its metadata. Changing columns or setting values takes UPDATE on the corpus, and deleting them DELETE (`opencontractserver/extracts/services/metadata.py`)
- **Data Types**: Support for STRING, TEXT, BOOLEAN, INTEGER, FLOAT, DATE, DATETIME, URL, EMAIL, CHOICE, MULTI_CHOICE, and JSON

## Complete Workflow Examples

### 1. Setting Up a Contract Management Corpus

Create the corpus:

```graphql
mutation CreateContractCorpus {
  createCorpus(
    title: "2024 Vendor Contracts"
    description: "All vendor contracts for fiscal year 2024"
  ) {
    ok
    message
    objId
  }
}
```

Then add the metadata columns to the corpus in `objId`. Each alias is a column of its own, so one
request can create the whole schema:

```graphql
mutation CreateContractSchema($corpusId: ID!) {
  contractType: createMetadataColumn(
    corpusId: $corpusId
    name: "Contract Type"
    dataType: "CHOICE"
    helpText: "Type of vendor contract"
    defaultValue: "Service Agreement"
    displayOrder: 1
    validationConfig: {
      required: true
      choices: ["Service Agreement", "Purchase Order", "NDA", "License Agreement", "Other"]
    }
  ) {
    ...Created
  }
  vendorName: createMetadataColumn(
    corpusId: $corpusId
    name: "Vendor Name"
    dataType: "STRING"
    helpText: "Legal name of the vendor/supplier"
    displayOrder: 2
    validationConfig: { required: true, min_length: 2, max_length: 200 }
  ) {
    ...Created
  }
  contractValue: createMetadataColumn(
    corpusId: $corpusId
    name: "Contract Value"
    dataType: "FLOAT"
    helpText: "Total contract value in USD"
    displayOrder: 3
    validationConfig: { required: true, min_value: 0, max_value: 10000000 }
  ) {
    ...Created
  }
  startDate: createMetadataColumn(
    corpusId: $corpusId
    name: "Start Date"
    dataType: "DATE"
    helpText: "Contract effective start date"
    displayOrder: 4
    validationConfig: { required: true }
  ) {
    ...Created
  }
  autoRenewal: createMetadataColumn(
    corpusId: $corpusId
    name: "Auto-Renewal"
    dataType: "BOOLEAN"
    helpText: "Does this contract automatically renew?"
    defaultValue: false
    displayOrder: 5
  ) {
    ...Created
  }
  departments: createMetadataColumn(
    corpusId: $corpusId
    name: "Departments"
    dataType: "MULTI_CHOICE"
    helpText: "Departments affected by this contract"
    displayOrder: 6
    validationConfig: {
      choices: ["IT", "HR", "Finance", "Operations", "Legal", "Marketing", "Sales"]
    }
  ) {
    ...Created
  }
  contractNumber: createMetadataColumn(
    corpusId: $corpusId
    name: "Contract Number"
    dataType: "STRING"
    helpText: "Unique contract identifier (Format: XX-YYYY-NNNNNN)"
    displayOrder: 7
    validationConfig: { regex_pattern: "^[A-Z]{2}-\\d{4}-\\d{6}$" }
  ) {
    ...Created
  }
  renewalTerms: createMetadataColumn(
    corpusId: $corpusId
    name: "Renewal Terms"
    dataType: "JSON"
    helpText: "Detailed renewal terms and conditions"
    displayOrder: 8
  ) {
    ...Created
  }
}

fragment Created on CreateMetadataColumn {
  ok
  message
  obj {
    id
    name
    dataType
  }
}
```

`dataType` is one of the types in the [reference](#data-type-reference) below. `validationConfig` has
the rules for it, and its keys are in snake case.

### 2. Setting Metadata Values for a Document

```graphql
mutation SetMetadataValue($documentId: ID!, $corpusId: ID!, $columnId: ID!, $value: GenericScalar!) {
  setMetadataValue(
    documentId: $documentId
    corpusId: $corpusId
    columnId: $columnId
    value: $value
  ) {
    ok
    message
    obj {
      id
      data
    }
  }
}
```

The same mutation creates a value and replaces it. `value` has the type that the column asks for:

| Column | `value` in the variables |
|--------|--------------------------|
| Contract Type | `"Service Agreement"` |
| Contract Value | `75000.00` |
| Start Date | `"2024-01-01"` |
| Auto-Renewal | `true` |
| Departments | `["IT", "Operations"]` |
| Renewal Terms | `{"notice_period_days": 90, "automatic_renewal": true}` |

`data` of the answer is an object with the value in it, as in `{"value": "Service Agreement"}`.

To set several values in one request, give each an alias:

```graphql
mutation SetContractDates($documentId: ID!, $corpusId: ID!, $startColumn: ID!, $endColumn: ID!) {
  startDate: setMetadataValue(
    documentId: $documentId
    corpusId: $corpusId
    columnId: $startColumn
    value: "2024-01-01"
  ) {
    ok
    message
  }
  endDate: setMetadataValue(
    documentId: $documentId
    corpusId: $corpusId
    columnId: $endColumn
    value: "2024-12-31"
  ) {
    ok
    message
  }
}
```

Each of them succeeds or fails on its own, so check `ok` of each.

### 3. Querying Metadata Schema and Values

The columns of a corpus, in their `displayOrder`:

```graphql
query GetCorpusMetadataSchema($corpusId: ID!) {
  corpusMetadataColumns(corpusId: $corpusId) {
    id
    name
    dataType
    helpText
    validationConfig
    defaultValue
    displayOrder
  }
}
```

The values of one document:

```graphql
query GetDocumentMetadata($documentId: ID!, $corpusId: ID!) {
  documentMetadataDatacells(documentId: $documentId, corpusId: $corpusId) {
    id
    data
    column {
      id
      name
      dataType
    }
  }
}
```

The values of several documents, for a grid:

```graphql
query GetMetadataOfDocuments($documentIds: [ID]!, $corpusId: ID!) {
  documentsMetadataDatacellsBatch(documentIds: $documentIds, corpusId: $corpusId) {
    documentId
    datacells {
      id
      data
      column {
        id
      }
    }
  }
}
```

How complete the metadata of a document is. `missingRequired` has the names of the required columns
without a value:

```graphql
query CheckMetadataCompletion($documentId: ID!, $corpusId: ID!) {
  metadataCompletionStatusV2(documentId: $documentId, corpusId: $corpusId) {
    totalFields
    filledFields
    missingFields
    percentage
    missingRequired
  }
}
```

### 4. Updating and Deleting

`updateMetadataColumn` changes the arguments that it gets. `validationConfig` is replaced as a whole,
so send all of its keys. The data type of a column cannot change:

```graphql
mutation UpdateContractTypeChoices($columnId: ID!) {
  updateMetadataColumn(
    columnId: $columnId
    validationConfig: {
      required: true
      choices: ["Service Agreement", "Purchase Order", "NDA", "Consulting Agreement", "Other"]
    }
  ) {
    ok
    message
  }
}
```

```graphql
mutation RemoveMetadataValue($documentId: ID!, $corpusId: ID!, $columnId: ID!) {
  deleteMetadataValue(documentId: $documentId, corpusId: $corpusId, columnId: $columnId) {
    ok
    message
  }
}
```

`deleteMetadataColumn(columnId:)` deletes a column with the values in it, unless an extract uses it.

## Error Handling

A value that does not fit the column is refused with `ok: false`, and `message` says why. The text
comes after "Error setting metadata value:", for example:

| Value | Message |
|-------|---------|
| `"not-an-email"` in an `EMAIL` column | "Contact Email must be a valid email address" |
| `-1000` with `min_value: 0` | "Contract Value must be at least 0" |
| A choice that is not in `choices` | "Contract Type must be one of: Service Agreement, Purchase Order, …" |
| `""` with `min_length: 2` | "Vendor Name must be at least 2 characters" |

`required` refuses nothing here. It makes a document without the value show up in `missingRequired`. An
empty text counts as a value, so use `min_length` against that. `value` cannot be `null`; delete the
value instead.
`opencontractserver/extracts/models.py::Datacell.clean` has the checks.

## Integration Patterns

### React

`frontend/src/graphql/metadataOperations.ts` has the operations of this page, and
`frontend/src/types/metadata.ts` the TypeScript types. `frontend/src/components/corpuses/CorpusMetadataSettings.tsx` edits the columns, and
`frontend/src/components/documents/DocumentMetadataGrid.tsx` the values.

### Python

A client sends any operation of this page with its variables. `SET_METADATA_VALUE` is the text of the
mutation [above](#2-setting-metadata-values-for-a-document):

```python
import requests


def send(operation: str, variables: dict, *, url: str, token: str) -> dict:
    response = requests.post(
        url,
        headers={"Authorization": f"Bearer {token}"},
        json={"query": operation, "variables": variables},
        timeout=30,
    )
    response.raise_for_status()
    answer = response.json()
    if answer.get("errors"):
        raise RuntimeError(answer["errors"])
    return answer["data"]


answer = send(
    SET_METADATA_VALUE,
    {
        "documentId": document_id,
        "corpusId": corpus_id,
        "columnId": column_id,
        "value": "Service Agreement",
    },
    url="https://your-opencontracts-instance.com/graphql/",
    token=token,
)
if not answer["setMetadataValue"]["ok"]:
    print(answer["setMetadataValue"]["message"])
```

Pass values as variables, as here. Values that are pasted into the text of the operation break it, or
change what it does.

## Data Type Reference

### Available Data Types

| Type | Description | Example Values | Keys in `validationConfig` |
|------|-------------|----------------|-------------------|
| `STRING` | Short text | `"Acme Corp"` | `min_length`, `max_length`, `regex_pattern` |
| `TEXT` | Long text | `"Contract notes..."` | The same |
| `URL` | Web addresses | `"https://example.com"` | The same |
| `EMAIL` | Email addresses | `"user@example.com"` | The same |
| `BOOLEAN` | True/false | `true`, `false` | |
| `INTEGER` | Whole numbers | `42`, `1000` | `min_value`, `max_value` |
| `FLOAT` | Decimal numbers | `1234.56`, `0.5` | `min_value`, `max_value` |
| `DATE` | Date only | `"2024-01-15"` | |
| `DATETIME` | Date and time | `"2024-01-15T10:30:00Z"` | |
| `CHOICE` | Single selection | `"Option A"` | `choices` (required) |
| `MULTI_CHOICE` | Multiple selections | `["Option A", "Option B"]` | `choices` (required) |
| `JSON` | Object or array | `{"key": "value"}` | |

Every type takes `required` too. `defaultValue` and `helpText` are arguments of the column, and not
keys of `validationConfig`. The server keeps `defaultValue` for clients, and creates no values from it.

## Best Practices

### 1. Schema Design

- **Use descriptive names**: Make column names clear and unambiguous
- **Include help text**: Add helpful descriptions for complex fields
- **Order thoughtfully**: Use `displayOrder` to control field presentation

### 2. Data Types

- **STRING vs TEXT**: Use STRING for short values (< 255 chars), TEXT for longer content
- **CHOICE vs MULTI_CHOICE**: Use CHOICE for single selections, MULTI_CHOICE for multiple
- **Date formats**: Dates are in ISO format (YYYY-MM-DD)
- **JSON validation**: Consider the complexity of JSON structures for user experience

### 3. Validation

- **Be specific with constraints**: Set appropriate min/max values and lengths
- **Use regex sparingly**: Only when necessary, and include clear help text
- **Required vs optional**: Carefully consider which fields should be required

### 4. Performance

- **Batch operations**: Set several values in one request with aliases, and read the metadata of several documents with `documentsMetadataDatacellsBatch`
- **Selective queries**: Only query the fields you need
- **Cache schema**: Metadata schemas change infrequently, cache them appropriately

### 5. Error Handling

- **Check `ok` field**: Always verify mutation success before proceeding
- **Display validation errors**: Show clear error messages to users
- **Graceful degradation**: Handle missing or invalid data appropriately

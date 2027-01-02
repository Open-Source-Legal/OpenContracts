# Data Extraction Tutorial

This tutorial walks through extracting structured data from documents using OpenContracts' extraction system.

The extraction pipeline is powered by an agent-based architecture using PydanticAI, which enables intelligent
document retrieval and structured data extraction. For technical implementation details, see the
[LLM Framework documentation](../../architecture/llms/README.md).

## Prerequisites

- OpenContracts instance running with Celery workers
- Documents uploaded to a corpus
- UPDATE on that corpus, which it takes to run an extract there

## Step 1: Create a Fieldset

A fieldset defines what data you want to extract from documents.

### Via Django Admin

1. Navigate to **Admin → Extracts → Fieldsets**
2. Click **"Add Fieldset"**
3. Enter:
   - **Name**: "Contract Terms"
   - **Description**: "Extract key terms from contracts"
4. Save

### Via GraphQL

```graphql
mutation CreateContractFieldset {
    createFieldset(
        name: "Contract Terms"
        description: "Extract key terms from contracts"
    ) {
        ok
        message
        obj {
            id
        }
    }
}
```

## Step 2: Define Columns

Columns specify individual fields to extract. Each needs a `query`, or a `matchText` in its place.
Next to a query, `matchText` can list example values, separated by `|||`. This request creates
four columns:

```graphql
mutation CreateContractColumns($fieldsetId: ID!) {
    parties: createColumn(
        fieldsetId: $fieldsetId
        name: "Parties"
        query: "Who are the contracting parties in this agreement?"
        outputType: "list[str]"
    ) {
        ok
        message
        obj {
            id
        }
    }
    effectiveDate: createColumn(
        fieldsetId: $fieldsetId
        name: "Effective Date"
        query: "What is the effective date of this contract?"
        outputType: "str"
        instructions: "Format as YYYY-MM-DD"
        limitToLabel: "date-clause"
    ) {
        ok
        message
        obj {
            id
        }
    }
    paymentTerms: createColumn(
        fieldsetId: $fieldsetId
        name: "Payment Terms"
        query: "What are the payment terms and amounts?"
        outputType: "str"
        mustContainText: "PAYMENT"
    ) {
        ok
        message
        obj {
            id
        }
    }
    termination: createColumn(
        fieldsetId: $fieldsetId
        name: "Termination Conditions"
        query: "Under what conditions can this contract be terminated?"
        outputType: "str"
        extractIsList: true
    ) {
        ok
        message
        obj {
            id
        }
    }
}
```

### Output Types

`outputType` is one of these:

- A primitive: `str`, `int`, `float` or `bool`
- A list of them, such as `list[str]`
- A record with one `name: type` field per line

`extractIsList` makes a list of any of them, which is how to get several records. An invalid type
is noticed when the extract runs, and the cells of that column fail.

### Constraints

- `instructions` tells the agent how to answer, for example "Numeric value only, no currency
  symbols".
- `mustContainText` narrows the search to the sections that have this text. If a document does not
  have it, nothing is found there.
- `limitToLabel` narrows it to what is annotated with this label. It has no effect on a document
  without such annotations.

[Tabula Razer](../../extract_and_retrieval/standalone_extraction.md) applies all of these.

## Step 3: Create an Extract

An extract links your fieldset to specific documents.

### Via Django Admin

1. Navigate to **Admin → Extracts → Extracts**
2. Click **"Add Extract"**
3. Configure:
   - **Name**: "Q4 Contract Analysis"
   - **Fieldset**: Select "Contract Terms"
   - **Corpus**: Select your corpus
   - **Documents**: Select documents to process
4. Save

### Via GraphQL

```graphql
mutation CreateExtract($fieldsetId: ID!, $corpusId: ID) {
    createExtract(
        name: "Q4 Contract Analysis"
        fieldsetId: $fieldsetId
        corpusId: $corpusId
    ) {
        ok
        msg
        obj {
            id
            documentCount
        }
    }
}
```

With a `corpusId`, the extract starts out with all documents of the corpus that you have READ on
yourself. Take out the ones you don't want with `removeDocsFromExtract`. Without a `corpusId` it
has none, and you add them:

```graphql
mutation ChooseDocuments($extractId: ID!, $documentIds: [ID]!) {
    addDocsToExtract(extractId: $extractId, documentIds: $documentIds) {
        ok
        message
    }
}
```

## Step 4: Run the Extraction

Start the extraction process to populate datacells.

### Via GraphQL

```graphql
mutation RunExtraction {
    startExtract(extractId: "your-extract-id") {
        ok
        message
    }
}
```

### Via Python Script

```python
from opencontractserver.extracts.services import ExtractService

extract = ExtractService.start(user, extract_id)
```

`extract` is `None` if `user` may not run it. To run several extracts, start each of them. The
cells of all extracts share the Celery workers.

## Step 5: Monitor Progress

### Check Extract Status

```graphql
query ExtractStatus($extractId: ID!) {
    extract(id: $extractId) {
        name
        started
        finished
        error
        fullDatacellList {
            id
            column {
                name
            }
            document {
                title
            }
            started
            completed
            failed
        }
    }
}
```

`finished` is set when the last cell has ended, whether or not it found something. The creator of
the extract also gets a notification.

### Monitor via Django Admin

1. Navigate to **Admin → Extracts → Extracts**
2. Click on your extract
3. View the status fields and related datacells

## Step 6: Access Results

Once extraction completes, retrieve the structured data.

### Query All Results

```graphql
query GetExtractResults($extractId: ID!) {
    extract(id: $extractId) {
        fullDatacellList {
            document {
                title
            }
            column {
                name
            }
            data
            correctedData
            completed
        }
    }
}
```

`data` is an object with the value in it, as in `{"data": "2024-01-15"}`. `correctedData` is what a
reviewer has entered instead, if anything. A large extract can be read in pages with
`extractedDatacells(first:, after:)`.

### Export to CSV

Open the extract in the app and choose **Export CSV**. In a Django shell:

```python
import csv

from opencontractserver.extracts.models import Extract

extract = Extract.objects.get(pk=extract_id)
columns = list(extract.fieldset.columns.all())
values = {
    (cell.document_id, cell.column_id): (cell.data or {}).get("data")
    for cell in extract.extracted_datacells.all()
}

with open("extract_results.csv", "w", newline="", encoding="utf-8") as file:
    writer = csv.writer(file)
    writer.writerow(["Document", *(column.name for column in columns)])
    for document in extract.documents.all():
        row = [values.get((document.pk, column.pk)) for column in columns]
        writer.writerow([document.title, *row])
```

## Asking Questions Instead

To explore documents without a fieldset, chat with the corpus. The chat uses a WebSocket at
`/ws/agent-chat/?corpus_id=…`, described in the
[protocol](../../architecture/websocket/protocol.md).

## Troubleshooting

### Common Issues

#### Extraction Fails Immediately

Check Celery workers are running. `compose/local/django/celery/worker/start` has the command and the
queues. Extraction uses the default queue, `celery`.

#### No Data Extracted

- Verify documents contain expected text
- Check `mustContainText` constraints aren't too restrictive
- Read `stacktrace` of the cell, which starts with a `failure_mode`. Only the creator of the cell and
  site administrators get it

#### Incorrect Data Types

See [Output Types](#output-types).

#### Slow Extraction

- Increase Celery worker count
- Use more specific queries to reduce search scope

### Debugging

Enable detailed logging:

```python
# settings.py
LOGGING = {
    'loggers': {
        'opencontractserver.tasks': {
            'level': 'DEBUG',
        },
    },
}
```

Check datacell errors:
```python
failed_cells = Datacell.objects.filter(
    extract=extract,
    failed__isnull=False
)
for cell in failed_cells:
    print(f"Column: {cell.column.name}")
    print(f"Document: {cell.document.title}")
    print(f"Error: {cell.stacktrace}")
```

## Best Practices

1. **Start Small**: Test with a few documents before processing entire corpus
2. **Iterate on Queries**: Refine column queries based on initial results, and compare the runs with `createExtractIteration` and `compareExtracts`
3. **Use Constraints**: Apply `mustContainText` and `limitToLabel` for accuracy
4. **Monitor Progress**: Check extraction status regularly
5. **Validate Results**: Spot-check extracted data for accuracy

## Next Steps

- Learn about [Vector Store Architecture](../../extract_and_retrieval/vector_stores.md)
- Explore [Corpus Queries](../../extract_and_retrieval/corpus_queries.md)
- Review [API Reference](../../extract_and_retrieval/api_reference.md)

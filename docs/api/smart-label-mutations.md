# Smart Label Mutations API Reference

## Overview

The Smart Label System provides two GraphQL mutations for intelligent label management with automatic labelset handling.

## Mutations

### `smartLabelSearchOrCreate`

Searches for existing labels or creates new ones, automatically handling labelset creation when needed.

#### Arguments

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `corpusId` | String | Yes | ID of the corpus |
| `searchTerm` | String | Yes | Label text to search or create |
| `labelType` | String | Yes | Type of label (SPAN_LABEL, TOKEN_LABEL, etc.) |
| `color` | String | No | Hex color for new label (default: #1a75bc) |
| `description` | String | No | Description for new label |
| `icon` | String | No | Icon identifier (default: "tag") |
| `createIfNotFound` | Boolean | No | Create label if not found (default: false) |
| `labelsetTitle` | String | No | Title for new labelset (auto-generated if not provided) |
| `labelsetDescription` | String | No | Description for new labelset |

#### Returns

`SmartLabelSearchOrCreateMutation` in `config/graphql/schema.graphql`. `labels` has what was
found, or the one label that was created. `labelset` is null if the caller cannot read the
label set itself.

#### Example

```graphql
mutation {
  smartLabelSearchOrCreate(
    corpusId: "Q29ycHVzVHlwZTox"
    searchTerm: "Contract Date"
    labelType: "SPAN_LABEL"
    createIfNotFound: true
    color: "#FF5733"
  ) {
    ok
    message
    labels {
      id
      text
      color
    }
    labelsetCreated
    labelCreated
  }
}
```

### `smartLabelList`

Lists all available labels for a corpus with status information.

#### Arguments

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `corpusId` | String | Yes | ID of the corpus |
| `labelType` | String | No | Filter by label type |

#### Returns

`SmartLabelListMutation` in `config/graphql/schema.graphql`. `canCreateLabels` says whether
`smartLabelSearchOrCreate` could add a label for the caller.

#### Example

```graphql
mutation {
  smartLabelList(
    corpusId: "Q29ycHVzVHlwZTox"
    labelType: "TOKEN_LABEL"
  ) {
    ok
    labels {
      id
      text
      labelType
      color
    }
    hasLabelset
    canCreateLabels
  }
}
```

## Behavior

### Search Logic
- Case-insensitive partial matching
- With `createIfNotFound`, spaces around `searchTerm` are ignored
- Searches the labels of `labelType` in the corpus's labelset that the caller may use
- Returns all matching labels. A new label is created only if there are none

### Creation Logic
1. **No Labelset Exists**:
   - Creates labelset with provided or auto-generated title
   - Associates labelset with corpus
   - Creates label in new labelset
   - All in single transaction

2. **Labelset Exists**:
   - Creates label in existing labelset
   - The default labelset of the installation is never changed. The corpus gets a copy of it
     first, and `labelsetCreated` is true

### Permissions
- `smartLabelSearchOrCreate` takes UPDATE on the corpus, `smartLabelList` READ
- Adding to a labelset takes UPDATE on that labelset as well
- A new label belongs to the caller, and a new labelset to the creator of the corpus

`opencontractserver/corpuses/services/labels.py::CorpusLabelService` has both operations.

## Error Handling

| Error | Message | Cause |
|-------|---------|-------|
| Permission Denied | "You don't have permission to update this corpus" | User lacks UPDATE permission |
| Not Found | "Corpus not found or permission denied." ("Corpus not found" from `smartLabelList`) | Invalid corpus ID, or no access to the corpus |
| Not Found | "Label set not found or permission denied." | No right to add to the labelset, or it has this label but not for the caller |
| Invalid Value | "Mutation failed due to error: text: Ensure this field has no more than 128 characters." | `createIfNotFound` is true and no label can have these values |

Every mutation that saves a label refuses the same values: a blank text, a text or icon
of more than 128 characters, an unknown label type, and a color that is not a hex code.
`LabelInputSerializer` (`config/graphql/annotation_serializers.py`) has the rules. Imports
and parsers do not use it, because their labels can have named colors such as "grey".

## Best Practices

1. **Use `createIfNotFound` judiciously**: Only set to `true` when user explicitly wants to create
2. **Provide meaningful descriptions**: Helps other users understand label purpose
3. **Use consistent colors**: Maintain visual consistency across label types
4. **Check `hasLabelset` first**: Use `smartLabelList` to check state before creation
5. **Handle all response fields**: Check `ok`, `labelCreated`, and `labelsetCreated` for complete state

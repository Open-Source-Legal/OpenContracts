# Corpus Folders API Reference for Frontend

## Quick Start

The corpus folders API provides hierarchical organization for documents within corpuses. This document focuses on the GraphQL API surface and integration points for frontend developers.

---

## GraphQL Types

`config/graphql/schema.graphql` has the types. Folders appear in three places:

- `CorpusFolderType` is a folder.
- `CorpusType.folders` has all folders of a corpus.
- `DocumentType.folderInCorpus(corpusId:)` is the folder of a document in one corpus. It is null
  for a document in the root.

**Important Notes:**
- `tags` is a JSON string like `"[\"tag1\", \"tag2\"]"`. Parse it with `JSON.parse()`, or with
  `frontend/src/graphql/queries/folders.ts::parseCorpusFolderTags`
- `myPermissions` has what the viewer may do in the corpus. Folders don't have permissions of
  their own, so it lists create, read, update and remove at most, as in `update_corpusfolder`
- `path` is a computed field showing the folder path with "/" separators. It starts below
  the nearest folder further up that the viewer cannot read, and `parent` is null there
- `documentCount` counts the documents directly in the folder, and `descendantDocumentCount`
  those in its subfolders as well

---

## Queries

### 1. Get All Folders in a Corpus

**Query:**
```graphql
query GetCorpusFolders($corpusId: ID!) {
  corpusFolders(corpusId: $corpusId) {
    id
    name
    description
    color
    icon
    tags
    path
    documentCount
    descendantDocumentCount
    created
    modified
    parent {
      id
      name
    }
    myPermissions
    isPublished
  }
}
```

**Response:**
```json
{
  "data": {
    "corpusFolders": [
      {
        "id": "Q29ycHVzRm9sZGVyVHlwZTox",
        "name": "Legal",
        "description": "Legal documents",
        "color": "#ff0000",
        "icon": "folder",
        "tags": "[\"important\"]",
        "path": "Legal",
        "documentCount": 5,
        "descendantDocumentCount": 23,
        "created": "2026-01-05T09:30:00+00:00",
        "modified": "2026-01-05T09:30:00+00:00",
        "parent": null,
        "myPermissions": ["read_corpusfolder", "update_corpusfolder"],
        "isPublished": false
      },
      {
        "id": "Q29ycHVzRm9sZGVyVHlwZToy",
        "name": "Contracts",
        "description": "",
        "color": "#05313d",
        "icon": "folder",
        "tags": "[]",
        "path": "Legal/Contracts",
        "documentCount": 18,
        "descendantDocumentCount": 18,
        "created": "2026-01-05T09:31:00+00:00",
        "modified": "2026-01-05T09:31:00+00:00",
        "parent": {
          "id": "Q29ycHVzRm9sZGVyVHlwZTox",
          "name": "Legal"
        },
        "myPermissions": ["read_corpusfolder", "update_corpusfolder"],
        "isPublished": false
      }
    ]
  }
}
```

**Usage:**
- Returns a **flat list** of all folders
- Frontend builds tree structure from `parent` relationships
- Use this query to populate the folder tree sidebar
- Returns only folders user has permission to view

`frontend/src/graphql/queries/folders.ts` has this query (`GET_CORPUS_FOLDERS`), the mutations
below, and `buildFolderTree`, which makes the tree. `folderTreeAtom` in
`frontend/src/atoms/folderAtoms.ts` keeps it.

### 2. Get Single Folder

**Query:**
```graphql
query GetCorpusFolder($id: ID!) {
  corpusFolder(id: $id) {
    id
    name
    path
    parent {
      id
      name
    }
    children {
      id
      name
      documentCount
    }
  }
}
```

**Usage:**
- Get detailed info about a specific folder
- Includes immediate children
- Use for folder detail views or breadcrumb construction

### 3. Get Documents in a Folder

**Query:**
```graphql
query GetDocumentsInFolder(
  $corpusId: String
  $folderId: String
  $limit: Int
  $cursor: String
) {
  documents(
    inCorpusWithId: $corpusId
    inFolderId: $folderId
    first: $limit
    after: $cursor
  ) {
    edges {
      node {
        id
        title
        description
      }
    }
    pageInfo {
      hasNextPage
      endCursor
    }
    totalCount
  }
}
```

**Values for `inFolderId`:**
- `null`, omitted, or `"__root__"`: every document of the corpus, whatever folder it is in.
  `"__root__"` without `inCorpusWithId` finds nothing
- Folder global ID: the documents in that folder **and all of its subfolders**. A folder of
  another corpus than `inCorpusWithId` finds nothing

Markdown and CAML documents are left out of a corpus unless `includeCaml` is true.

To show only what is directly in the root or a folder, compare `folderInCorpus(corpusId:)` of each
document. `config/graphql/filters.py::DocumentFilter.in_folder` has the rule, and
`GET_DOCUMENTS` in `frontend/src/graphql/queries.ts` is the query that the app sends.

---

## Mutations

### 1. Create Folder

**Mutation:**
```graphql
mutation CreateCorpusFolder(
  $corpusId: ID!
  $name: String!
  $parentId: ID
  $description: String
  $color: String
  $icon: String
  $tags: [String]
) {
  createCorpusFolder(
    corpusId: $corpusId
    name: $name
    parentId: $parentId
    description: $description
    color: $color
    icon: $icon
    tags: $tags
  ) {
    ok
    message
    folder {
      id
      name
      path
      parent {
        id
      }
    }
  }
}
```

Leave out `parentId` for a folder at the root.

**Example Variables:**
```json
{
  "corpusId": "Q29ycHVzVHlwZTox",
  "name": "2024 Contracts",
  "parentId": "Q29ycHVzRm9sZGVyVHlwZToy",
  "description": "All contracts from 2024",
  "color": "#3498db",
  "icon": "folder",
  "tags": ["2024", "active"]
}
```

**Success Response:**
```json
{
  "data": {
    "createCorpusFolder": {
      "ok": true,
      "message": "Folder created successfully",
      "folder": {
        "id": "Q29ycHVzRm9sZGVyVHlwZTo1",
        "name": "2024 Contracts",
        "path": "Legal/Contracts/2024 Contracts",
        "parent": {
          "id": "Q29ycHVzRm9sZGVyVHlwZToy"
        }
      }
    }
  }
}
```

**Error Response:**
```json
{
  "data": {
    "createCorpusFolder": {
      "ok": false,
      "message": "A folder named '2024 Contracts' already exists in this location",
      "folder": null
    }
  }
}
```

**Permission Required:** UPDATE on corpus

### 2. Update Folder

**Mutation:**
```graphql
mutation UpdateCorpusFolder(
  $folderId: ID!
  $name: String
  $description: String
  $color: String
  $icon: String
  $tags: [String]
) {
  updateCorpusFolder(
    folderId: $folderId
    name: $name
    description: $description
    color: $color
    icon: $icon
    tags: $tags
  ) {
    ok
    message
    folder {
      id
      name
      description
      color
      icon
      tags
    }
  }
}
```

**Notes:**
- All fields except `folderId` are optional
- Only provided fields will be updated
- Cannot change parent (use `moveCorpusFolder` instead)

**Permission Required:** UPDATE on corpus

### 3. Move Folder

**Mutation:**
```graphql
mutation MoveCorpusFolder(
  $folderId: ID!
  $newParentId: ID
) {
  moveCorpusFolder(
    folderId: $folderId
    newParentId: $newParentId
  ) {
    ok
    message
    folder {
      id
      name
      path
      parent {
        id
        name
      }
    }
  }
}
```

`newParentId: null` moves the folder to the root.

**Validation:**
- Cannot move folder into itself
- Cannot move folder into its own descendants (circular reference)
- Cannot move folder to different corpus
- Duplicate names under new parent will fail

**Permission Required:** UPDATE on corpus

### 4. Delete Folder

**Mutation:**
```graphql
mutation DeleteCorpusFolder(
  $folderId: ID!
  $deleteContents: Boolean
) {
  deleteCorpusFolder(
    folderId: $folderId
    deleteContents: $deleteContents
  ) {
    ok
    message
  }
}
```

**Behavior:**
- `deleteContents: false` (default):
  - Moves child folders to this folder's parent
  - Moves the documents directly in this folder to the corpus root. Those in child folders stay
    where they are

- `deleteContents: true`:
  - Deletes folder and all subfolders
  - Moves every document in them to the trash, from where it can be restored

**Permission Required:** DELETE on corpus

### 5. Move Document to Folder

**Mutation:**
```graphql
mutation MoveDocumentToFolder(
  $documentId: ID!
  $corpusId: ID!
  $folderId: ID
) {
  moveDocumentToFolder(
    documentId: $documentId
    corpusId: $corpusId
    folderId: $folderId
  ) {
    ok
    message
    document {
      id
      title
    }
  }
}
```

`folderId: null` moves the document to the corpus root.

**Notes:**
- Replaces any existing folder assignment for this document in this corpus
- Document must already be in the corpus
- Folder must be in the same corpus

**Permission Required:** UPDATE on corpus

### 6. Bulk Move Documents to Folder

**Mutation:**
```graphql
mutation MoveDocumentsToFolder(
  $documentIds: [ID]!
  $corpusId: ID!
  $folderId: ID
) {
  moveDocumentsToFolder(
    documentIds: $documentIds
    corpusId: $corpusId
    folderId: $folderId
  ) {
    ok
    message
    movedCount
  }
}
```

`movedCount` leaves out documents that were in that folder already. If one of the documents is not
in the corpus, none is moved.

**Response:**
```json
{
  "data": {
    "moveDocumentsToFolder": {
      "ok": true,
      "message": "Successfully moved 15 document(s)",
      "movedCount": 15
    }
  }
}
```

**Permission Required:** UPDATE on corpus

---

## Integration Patterns

The app already has these, so use them instead of writing your own:

| To do this | Use |
|------------|-----|
| Build the tree, or the path to a folder | `buildFolderTree`, `buildFolderBreadcrumb` and `getAllDescendantFolderIds` in `frontend/src/graphql/queries/folders.ts` |
| Read the tree, the path or one folder | `folderTreeAtom`, `folderBreadcrumbAtom` and `folderMapAtom` in `frontend/src/atoms/folderAtoms.ts` |
| Decide whether to offer changes | `canCreateFoldersAtom` in the same file. It looks for `update_corpus` in `myPermissions` of the corpus |
| Create, edit, move or delete a folder | The modals in `frontend/src/components/corpuses/folders/`. After a mutation they fetch `GET_CORPUS_FOLDERS` again instead of changing the Apollo cache |
| Drag documents and folders | `frontend/src/components/corpuses/folders/FolderDocumentBrowser.tsx` |

---

## Error Handling

All mutations return `ok` and `message`, and what they changed. A refusal has `ok: false` and no
GraphQL error. Common messages:

| Message | Meaning |
|---------|---------|
| "Permission denied: You do not have write access to this corpus" | No UPDATE on the corpus |
| "Permission denied: You do not have delete access to this corpus" | No DELETE on the corpus |
| "A folder named 'X' already exists in this location" | Duplicate name under the same parent |
| "Folder not found" | No such folder in a corpus that the user can read |
| "Resource not found" | The same for the corpus or parent of a new folder |
| "Corpus not found", "Document not found" | The same when a document is moved |
| "Cannot move a folder into itself", "Cannot move a folder into one of its descendants" | Circular move |
| "Document does not belong to this corpus" | The document has to be added to the corpus first |

`opencontractserver/corpuses/services/folders.py` and `folder_documents.py` next to it word them.

---

## Rate Limiting

`moveDocumentsToFolder` is limited as `RateLimits.WRITE_HEAVY`, and the other mutations as
`RateLimits.WRITE_LIGHT`. See [Rate Limiting](../development/rate-limiting.md).

---

## Quick Reference: Mutation Permissions

| Mutation | Permission Required |
|----------|-------------------|
| `createCorpusFolder`, `updateCorpusFolder`, `moveCorpusFolder` | UPDATE on the corpus |
| `moveDocumentToFolder`, `moveDocumentsToFolder` | UPDATE on the corpus |
| `deleteCorpusFolder` | DELETE on the corpus |

**Key Points:**
- Folders have NO separate permissions - their corpus decides
  (`opencontractserver/shared/services/authorization/corpuses.py::can_access_folder`)
- A public corpus lets everyone read its folders, and nobody change them who could not otherwise

---

## Common Workflows

- **Open a corpus**: query `corpusFolders`, build the tree, and query `documents` with
  `inCorpusWithId`.
- **Open a folder**: set `?folder=` in the URL, and query `documents` with `inFolderId`. See the
  [routing system](../frontend/routing_system.md#route-patterns).
- **Move a document or folder**: after `moveDocumentToFolder` or `moveCorpusFolder`, fetch the
  folders again, because their document counts and paths have changed.

# Corpus Folders Implementation

How folders organize the documents of a corpus. For the GraphQL API see the
[API reference](./corpus_folders_api_reference.md).

## Overview

The folder system allows users to organize documents within corpuses using a tree structure. Key design decisions:

- **ONE folder per document per corpus** (document can be in different folders in different corpuses)
- Documents not in a folder are in the "corpus root"
- The corpus decides who may read or change its folders (no separate folder permissions)
- TreeNode-based implementation for efficient hierarchy queries
- All folders of a corpus are loaded at once, because they are small. Documents are loaded in pages

## Backend

### 1. Database Models (`opencontractserver/corpuses/models.py`)

**CorpusFolder Model:**
- TreeNode-based hierarchy using django-tree-queries
- Fields: name, corpus FK, parent FK, description, color, icon, tags (JSONField), is_public, creator, timestamps
- Uses `PermissionedTreeQuerySet.as_manager(with_tree_fields=True)`
- Methods: `get_path()`, `get_document_count()`, `get_descendant_document_count()`
- Unique constraint: folder name must be unique per parent within corpus
- Validation: parent must be in same corpus

**DocumentPath.folder Field (Source of Truth):**
- Document folder assignment is stored in `DocumentPath.folder` field
- Each `DocumentPath` record links a document to a corpus with optional folder
- `DocumentPath.folder` can be `NULL` for documents at corpus root
- One active folder per document per corpus (enforced via DocumentPath constraints)
- Validation: folder must belong to same corpus as the DocumentPath

> **Note:** The `CorpusDocumentFolder` model was removed in migration `0026_remove_corpusdocumentfolder.py`.
> `DocumentPath.folder` is the single source of truth for folder assignments.

**Migrations:**
- `0024_corpusfolder_corpusdocumentfolder_and_more.py`: Initial CorpusFolder model
- `0025_corpusfolder_is_public.py`: Added is_public field for permission queries
- `0026_remove_corpusdocumentfolder.py`: Removed CorpusDocumentFolder (DocumentPath.folder is source of truth)

### 2. Services

All rules are in the service layer. The GraphQL mutations only decode IDs
(`config/graphql/corpus_folder_mutations.py`).

- `opencontractserver/corpuses/services/folders.py::FolderCRUDService` reads, creates, changes,
  moves and deletes folders. Changing them takes UPDATE on the corpus, and deleting one DELETE.
- `opencontractserver/corpuses/services/folder_documents.py::FolderDocumentService` moves
  documents. Each move adds a `DocumentPath`, so the history of a document has its folders.

A renamed or moved folder changes the stored paths of all documents below it, in the same
transaction (`CorpusPathService.reconcile_paths_after_folder_change`).

`deleteCorpusFolder` has two modes:

| `deleteContents` | Folders in it | Documents |
|------------------|---------------|-----------|
| `false` (default) | Move to the parent of the deleted folder | Those directly in the folder move to the corpus root |
| `true` | Are deleted | All of them move to the trash, and can be restored |

The app always deletes the contents too.

### 3. Filtering documents

`config/graphql/filters.py::DocumentFilter.in_folder` takes a folder ID and finds the documents in
that folder and its subfolders. `"__root__"` means that no folder is selected, and finds every
document of the corpus.

### 4. Tests

- `opencontractserver/tests/test_corpus_folders.py`: models, hierarchy, constraints and permissions
- `opencontractserver/tests/test_corpus_folder_mutations.py`: the mutations

## Frontend

| What | Where |
|------|-------|
| Queries, mutations, types and tree helpers | `frontend/src/graphql/queries/folders.ts` |
| State: selected folder, tree, open modals, what is dragged | `frontend/src/atoms/folderAtoms.ts` |
| Folder tree, breadcrumb, cards, modals, trash | `frontend/src/components/corpuses/folders/` |
| Documents of the selected folder | `frontend/src/components/documents/CorpusDocumentCards.tsx` |
| Component tests | `frontend/tests/folders/` |

The selected folder is in the URL as `?folder=`, and `CentralRouteManager` reads it from there. See
[Route Patterns](../frontend/routing_system.md#route-patterns).

`expandedFolderIdsAtom` is stored in the browser, so the tree opens as it was left.

## Edge Cases

- Two folders with the same name under one parent: refused
- Moving a folder into itself or a descendant: refused
- A parent in another corpus: refused
- A document that is in a folder already: moves
- Two documents with the same file name in one folder: the one that is moved there gets a suffix
- A folder below one that is behind an [ethical wall](../permissioning/ethical_walls.md): shows at
  the top of the tree, with a path that starts there

## Related Documentation

- [Permissioning Guide](../permissioning/consolidated_permissioning_guide.md)
- [Routing System](../frontend/routing_system.md)
- [Document Versioning](../architecture/document_versioning.md), for `DocumentPath`

## Questions & Decisions Log

**Q: Should folders have separate permissions from corpus?**
A: No. Folders inherit corpus permissions to keep the model simple. Users who can edit a corpus can manage its folders.

**Q: Can a document be in multiple folders within a corpus?**
A: No. ONE folder per document per corpus. This simplifies UI and prevents ambiguity. Document can be in different folders in different corpuses.

**Q: How to handle documents not in any folder?**
A: They're in the "corpus root". `DocumentPath.folder = NULL` means document is at root. The tree shows "Corpus Root" at the top, which lists every document of the corpus.

**Q: Should we paginate folder list?**
A: No. Folders are lightweight metadata. Load all folders eagerly (flat list), build tree on client. Paginate documents per folder.

**Q: What about very deep hierarchies?**
A: No artificial depth limit. The breadcrumb shortens a long path. In practice, most corpuses won't exceed 5-6 levels.

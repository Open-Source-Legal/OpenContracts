# Structural vs Non-Structural Annotations

- **Structural** annotations are the parts of a document that a parser finds:
  headings, paragraphs, tables, figures. Nobody edits them (superusers aside).
- **Non-structural** annotations are what people and analyses add. Each belongs
  to one document and one corpus.

## Parser output is stored once

Adding a document to a corpus makes a new `Document` there. Its parser output is
not copied: every copy points at the same `StructuralAnnotationSet`
(`opencontractserver/annotations/models.py`) through
`Document.structural_annotation_set`. A fork or an import on the same server
shares the set as well.

| | Structural, in a set | Non-structural |
|---|---|---|
| `document` | empty | the document |
| `structural_set` | the set | empty |
| `corpus` | empty | the corpus |
| Shown in | every copy of the document | that document in that corpus |

A database constraint enforces that a row has a document or a set, never both.
`opencontractserver/utils/structural_sets.py::create_structural_annotation_set`
moves the rows into the set after parsing, and is the only place that clears
their document and corpus. A row in a set that names a corpus shows in that
corpus only, so forks would miss it.

**One set holds one parse.** `content_hash` is the hash of the file. A second
upload of the same bytes is an independent document
([Document Versioning](./document_versioning.md)), so it gets its own set with a
suffix on the hash. Migration `annotations/0110` applied both rules to existing
data.

**Embeddings** hang off the shared annotations, one per embedder. When a copy
enters a corpus with another embedder, `ensure_embeddings_for_corpus`
(`opencontractserver/tasks/corpus_tasks.py`) adds the missing vectors.

**Deletion.** Removing one copy leaves the set to the others. The set goes with
the last document that uses it (`_gc_orphan_structural_set`).

## Reading

Do not filter annotations on `corpus_id` alone, because that leaves out the
parser output. Use the services, which apply permissions as well:

- one document: `AnnotationService.get_document_annotations`
- one corpus: `AnnotationService.get_corpus_annotations`
- search: `BaseService.filter_retrievable`

A shared row has no document or corpus of its own, so GraphQL answers `document`
and `corpus` from the view it was loaded in. A resolver that returns annotations
must add `AnnotationService.structural_document_prefetch` with that corpus or
document. Without it, both fields are null for parser output.

## Materialised Subtree Groups (`OC_SUBTREE_GROUP`)

Structural parsing produces a hierarchy of annotations connected by
`Annotation.parent` self-FKs and explicit `OC_PARENT_CHILD_LABEL_NAME`
relationships. To make "give me the surrounding block of an annotation hit"
queries cheap, every non-leaf node also gets a pre-materialised
`OC_SUBTREE_GROUP` `Relationship` row whose **source** is that ancestor and
whose **targets** are the ancestor's full transitive descendant set.

Retrieval can then surface the larger block of an annotation hit with a single
join instead of running a recursive CTE per result.

### Where this happens

`BaseParser.save_parsed_data` calls `build_subtree_groups_for_document` (in
`opencontractserver/utils/subtree_groups.py`) between the relationship-import
step and the structural-set migration. The system label `OC_SUBTREE_GROUP` is
resolved by filter-first / create-as-fallback (ignoring `creator`), so the
label never silently forks per-user.

### Guardrails

- Groups whose descendant set exceeds `SUBTREE_GROUP_MAX_DESCENDANTS` (default
  500) are skipped with a warning.
- The walker prunes branches deeper than `SUBTREE_GROUP_MAX_DEPTH` (default
  32) and detects cycles defensively via on-stack tracking.

### Re-parse safety

Prior `OC_SUBTREE_GROUP` rows are deleted from both `document`-scoped and
`structural_set`-scoped tables before re-materialisation, and newly created
rows are attached directly to the existing `StructuralAnnotationSet` when one
is already linked to the document — so re-parsing never leaves orphan rows.

## Tests

- `test_shared_parser_output.py`: forks, repeated uploads, GraphQL links, migration 0110
- `test_structural_annotation_sets.py`: model and constraints
- `test_structural_annotation_portability.py`: copies between corpora
- `test_query_optimizer_structural_sets.py`: document queries

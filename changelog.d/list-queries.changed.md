- **Lists of annotations open faster.** `AnnotationService.get_corpus_annotations` and the other lists in
  `opencontractserver/annotations/services/`, `analyzer/services/analysis_service.py`,
  `extracts/services/extract_service.py` and the `documentRelationships` queries no longer end in `DISTINCT`.
  None of them has duplicates to remove, and PostgreSQL spent most of the request planning how to compare
  every column of every joined table. Filters by page, extract and label set use `EXISTS` or a subquery instead
  of a join. A page of annotations of a corpus went from about 250–430 ms to 90 ms on generated data
  (1,050,000 annotations). `tests/permissioning/test_lists_without_duplicates.py` covers the service lists too.
- Every connection sorts by the ID of the row last (`config/graphql/core/relay.py::_in_fixed_order`), so its
  pages cover rows with equal sort keys, such as annotations of one page, once.
- A check for CRUD or ALL on many rows asks for READ once instead of once for each action in it
  (`authorization/standard.py::authorized`).
- `documentPaths` applies the rule for `DocumentPath` in its own query, and no longer loads the IDs of all
  readable corpuses first (`config/graphql/document_types.py::_get_queryset_DocumentPathType`).

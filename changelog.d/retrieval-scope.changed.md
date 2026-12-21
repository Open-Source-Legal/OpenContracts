- **Permission subqueries on corpora no longer walk the corpus tree.**
  `Corpus.objects` orders every query with a recursive CTE over the whole
  table, and each `corpus__in=Corpus.objects.filter(readable(...))` subquery
  paid for it. `authorization/standard.py::readable_rows` drops the tree
  columns. On 5,000 corpora a corpus-scoped permission query fell from 17.6 ms
  to 4.6 ms and a corpus annotation listing from 13.6 ms to 2.7 ms; the cost
  no longer grows with the number of corpora.
- **A scoped search issues fewer queries.** The store folds visibility and
  live document checks into the scope query and reads block text with the
  visible endpoint IDs. GraphQL checks corpus access before selecting the
  corpus embedder.
- **Discover document search no longer loads annotation data.**
  `discoverDocuments` (`config/graphql/discover_queries.py`) ranked candidates
  on the default document queryset, which loads every annotation, note,
  relationship and analysis row of each document, up to 800 documents per
  request, to read their primary keys. It now uses the lightweight queryset
  (its result card shows title, description and creator), and the semantic arm
  drops prefetches for all five discover searches.
- `semanticSearch` and `semanticSearchRelationships` return an empty page
  when `offset` exceeds 1,000. `searchConversations` and `searchMessages`
  cap `topK` at 200 and treat null as the field default of 100 and 10,
  respectively.
- Vector stores may no longer hold permission rules
  (`tests/architecture/test_retrieval_scope.py`). See "Retrieval scope" in
  `docs/permissioning/consolidated_permissioning_guide.md`.

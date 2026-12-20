- **Permission subqueries on corpora no longer walk the corpus tree.**
  `Corpus.objects` orders every query with a recursive CTE over the whole
  table, and each `corpus__in=Corpus.objects.filter(readable(...))` subquery
  paid for it. `authorization/standard.py::readable_rows` drops the tree
  columns. On 5,000 corpora a corpus-scoped permission query fell from 17.6 ms
  to 4.6 ms and a corpus annotation listing from 13.6 ms to 2.7 ms; the cost
  no longer grows with the number of corpora.
- **A scoped search issues fewer queries.** The store's two visibility
  pre-checks, its "any live documents" check and the duplicate pre-checks in
  the `semanticSearch` and `semanticSearchRelationships` resolvers are folded
  into the one scope query. The scope has no joins and no DISTINCT, so a vector
  index can stop at the requested number of rows.
- **Discover document search no longer loads annotation data.**
  `discoverDocuments` (`config/graphql/discover_queries.py`) ranked candidates
  on the default document queryset, which loads every annotation, note,
  relationship and analysis row of each document, up to 800 documents per
  request, to read their primary keys. It now uses the lightweight queryset
  (its result card shows title, description and creator), and the semantic arm
  drops prefetches for all five discover searches.
- `semanticSearch` and `semanticSearchRelationships` cap `offset` at
  `SEMANTIC_SEARCH_MAX_OFFSET` (1,000), and `searchConversations` and
  `searchMessages` cap `topK` at `SEMANTIC_SEARCH_MAX_RESULTS`. A search ranks
  `limit + offset` rows, so an unbounded offset let one request rank every
  readable row.
- Vector stores may no longer hold permission rules
  (`tests/architecture/test_retrieval_scope.py`). See "Retrieval scope" in
  `docs/permissioning/consolidated_permissioning_guide.md`.

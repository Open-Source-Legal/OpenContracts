- **Checking access to citations no longer slows down with every document a person can
  read.** `opencontractserver/shared/services/authorization/links.py` wrote the ids of
  every readable corpus and document into each citation query, up to eight times. With
  50,000 readable documents the References panel waited 5.9 s for 6.4 MB of SQL. It is now
  0.1 s and 39 KB, because the rule asks with `EXISTS` for each citation. Who sees which
  citation is unchanged. `CorpusReferenceService.for_document` first collects the
  citations of the document, `current_sources` asks for own and structural sources
  separately, and the GraphQL type (`config/graphql/annotation_types.py`) filters the rows
  it is given instead of looking them up again. A query over very many citations can be
  slower for someone who can read little. Figures and a script to repeat them are in
  `docs/test_scripts/citation_access_query_cost.md`.

- **Every GraphQL mutation has a rate limit.** About 80 had none, among them
  `deleteMultipleDocuments`, `createNote`, `forkCorpus` and `startExtract`. They now carry
  `RateLimited` (`config/graphql/ratelimits.py`), which goes by the tier of the user and
  counts each mutation by itself. The new category `WRITE_SERIES` (150 a minute, or
  `RATELIMIT_WRITE_SERIES`) is for what the interface sends once for each row, such as cell
  values. `opencontractserver/tests/test_mutation_rate_limits.py` fails for a mutation
  without a limit.

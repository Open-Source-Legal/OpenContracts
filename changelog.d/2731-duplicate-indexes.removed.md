- **77 indexes that repeated another index (#2731).** `Meta.indexes` listed
  columns that Django already indexes for a foreign key, `db_index` or a unique
  constraint, and older `RunSQL` migrations added some of them a third time.
  `annotations_annotation` alone had 11 exact copies, which every write had to
  maintain. The `*_drop_duplicate_indexes` migrations in eight apps drop them
  with `DROP INDEX CONCURRENTLY`, so they do not block reads or writes. No query
  loses an index: one copy of each stays.
  `opencontractserver/tests/architecture/test_duplicate_indexes.py` keeps new
  copies out.

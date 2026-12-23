- **`myPermissions` is loaded once per list (#2731).** The rows of a connection
  now share one lookup of the viewer's grants
  (`opencontractserver/shared/prefetch_attrs.py::load_permission_prefetches`)
  instead of two queries each. With the foreign keys batched as well, opening a
  thread of 30 messages takes at most 20 queries instead of 128 and a page of 20
  corpuses 12 instead of 68.

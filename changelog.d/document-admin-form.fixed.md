- **The admin form of a document can be saved again.** It failed with a server error for
  every document that has an earlier version (`'DocumentManager' object has no attribute
  'ancestors'`, now in `opencontractserver/shared/Managers.py`), and it refused a
  document that is not processed yet, because it asked for both processing dates
  (`opencontractserver/documents/admin.py`).

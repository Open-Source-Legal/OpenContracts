- **Groups and API tokens are managed by superusers in the admin site.** Their pages
  (`opencontractserver/users/admin.py::GroupAdmin` and `ApiTokenAdmin`) no longer open to
  other staff, whatever permissions they have. This goes with who edits rights in the
  account admin. Nothing changes for superusers.

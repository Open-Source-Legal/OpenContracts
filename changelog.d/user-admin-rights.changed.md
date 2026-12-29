- **Rights are edited by superusers in the account admin.** In
  `opencontractserver/users/admin.py::UserAdmin`, `is_superuser`, `groups` and
  `user_permissions` are read-only for other staff, who manage the accounts that hold no
  more permissions than their own. Nothing changes for superusers.

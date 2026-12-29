- **The box that activates an account is labelled "Active".** `User.is_active`
  (`opencontractserver/users/models.py`) was shown as "Disabled Account", the opposite of
  what the box does. Migration `users.0035` changes the label only.

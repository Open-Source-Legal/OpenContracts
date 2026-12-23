- `shared/permission_cache.py`, a second cache of permission decisions that only
  tests ever switched on, and `_default_user_can`, another name for `can_access`.
- `config/graphql/permissioning/`, the permission middleware of the old GraphQL
  library, which nothing installed any more.

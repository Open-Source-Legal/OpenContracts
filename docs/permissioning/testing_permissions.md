# Testing permissions

## Backend

Rules are tested in `opencontractserver/tests/permissioning/`, against PostgreSQL and,
where users reach them that way, through GraphQL, MCP or a task.

| To test | Start from |
| --- | --- |
| The rule of a model | `test_policies.py`. Add a row to `build_rows`; it is checked for every kind of user, public, private and behind a wall |
| That a list and a check agree | `test_authorization_invariants.py`, and `test_random_worlds.py` for combinations that nobody wrote down. After changing a rule, run that with `RANDOM_WORLDS=200` |
| What a delete or a copy does to other rows | `test_rows_that_go_along.py`, and `test_deletion.py` for legal holds |
| A GraphQL answer for one user | `opencontractserver/tests/helpers.py::execute_as` |
| A mutation | `test_mutations_follow_checks.py`. Add it to `CHANGES`, to `CALLS` with the rights that it takes, or to `RESERVED`. If it needs more around it, name the module that runs it as somebody who may and as somebody who may not in `TESTED_IN` |
| A field of a model's type that has no resolver | `test_plain_fields.py` |
| Search | `test_retrieval_isolation.py` |
| Ethical walls | `test_ethical_walls.py`, with its `enforced` decorator |
| What a check costs | `test_permission_costs.py` |
| That code uses the services | `opencontractserver/tests/architecture/` |

```bash
docker compose -f test.yml run django pytest opencontractserver/tests/permissioning -n 4 --dist loadscope
```

Things that go wrong:

- **Test someone other than the creator.** The creator has every right, so a check of
  their access proves nothing about grants.
- **Test both answers.** Show that access starts with the grant and ends without it.
- **Compare with a row that does not exist.** A hidden row has to give the same answer.
- **Load the row again after changing a grant**, unless `set_permissions_for_obj_to_user`
  made the change. Grants are remembered on the loaded instance.
- **A superuser does not see other people's data.** Using one does not get a test past a
  check.

## Frontend

The browser only decides which controls to show. `frontend/tests/mocks/permissionMocks.ts`
has documents and corpuses with chosen rights (`PERMISSION_SCENARIOS`,
`createPermissionMocks`). Examples:

- `frontend/src/utils/__tests__/transform.permissions.test.ts`: from GraphQL names to
  `CAN_…` values
- `frontend/src/utils/__tests__/annotationPermissions.test.ts`: which annotations can be
  edited
- `frontend/tests/HighlightItemPermissions.ct.tsx`: controls in a component

```bash
cd frontend && yarn test:ct --reporter=list -g "permission"
```

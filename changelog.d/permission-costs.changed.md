- Permission checks do less work (`authorization/standard.py::get_users_permissions_for_obj`,
  `shared/services/authorization/`):
  - The first check on an object reads its direct and group grants in 1 query. It
    took 6, and 26 for someone in five groups.
  - Loading one document through the services no longer loads all of its
    annotations, relationships, notes and rows (1 query, was 8). Loading a corpus
    no longer walks the tree of all corpuses.
  - Subqueries on corpuses and folders leave the tree walk out
    (`shared/QuerySets.py::PermissionedTreeQuerySet.resolve_expression`), so checks
    no longer slow down as the number of corpuses grows.
- What an access check remembers for one request now has one home
  (`shared/request_memo.py`), and the three checks for a row that someone else has
  locked share `authorization/standard.py::is_locked_by_other`.

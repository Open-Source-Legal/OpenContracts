- **What somebody may do with an annotation or relationship is worked out in one place.**
  `BaseService.rights` answers for lists, pages and single rows, and replaces the flags that the services of
  documents, annotations and relationships computed in SQL (`project_rights`, `row_rights`, `load_for_flags`).
  It asks once for rows that are alike (`rules.py::Rule.facts`).
- `myPermissions` of folders and research reports comes from the same function as everywhere else
  (`config/graphql/core/permissions.py`). It names what `user_can` allows. So an annotation or relationship
  has `create_…` for those who hold CREATE on all that it belongs to, and never `publish_…`, which nobody can do
  with one. A folder has `create_`, `read_`, `update_` and `remove_corpusfolder`, and a report also has
  `create_researchreport`. `canViewHistory` is READ on the document itself.
- Label sets, folders and relationships between documents are checked many at a time by one query
  (`Policy.change`). `Policy.parents` says once what a row belongs to, for checks, explanations and the
  audit trail.
- Services mark the rows that they have checked with `authorization/checked.py::checked` instead of a column of
  the query.
- **Annotation lists and checks take less time.** The live documents of a corpus are looked up before the list of
  all documents that the user can read (46 to 7 ms for a check on generated data). The subqueries for grants
  are turned into SQL once per request (`shared/db_utils.py::CompiledOnce`). Listing the
  annotations of a document with `myPermissions` takes a quarter less time, and the rights to 5,000 annotations
  about a seventh of what they took.
- Every GraphQL field that returns a plain list answers per-row fields once for the whole list
  (`config/graphql/core/pages.py::list_as_pages`).

- Checking many annotations or relationships at once (`BaseService.allowed`, `rights` and
  `get_all_or_none`) looked up the document and corpus of each row by itself. 50
  annotations on 50 documents took 112 queries and now take 8, as many as 5 do. The same
  goes for people behind an ethical wall, where the walls around both parents were looked
  up row by row as well (`shared/services/authorization/policies.py::load_for_checks`,
  `annotations.py::parents_for_request`). The answers are those of a single check.

- Checking many annotations or relationships at once (`BaseService.allowed`, `rights` and
  `get_all_or_none`) looked up the document and corpus of each row again, right after
  loading them together. 50 annotations on 50 documents took 112 queries and now take 8,
  as many as 5 do (`shared/services/authorization/policies.py::load_for_checks`). The
  answers are the same.

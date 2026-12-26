- **The architecture guards see more.**
  `opencontractserver/tests/architecture/test_authorization_consumers.py` now reads all of
  `opencontractserver/`, services included, except `shared/`, models, the admin site and
  commands. It looks for rows fetched by creator, id or slug alone in tasks and agent
  tools too. It recognises slugs, lists of ids, `get_object_or_404`, `in_bulk`, updates
  and deletes, and comparisons with `author`. Exceptions are listed by function.
  `test_tool_target_ids.py` finds tool parameters that nobody checks. About 40 direct
  `visible_to_user` and `user_can` calls in services go through `BaseService` instead.
  `CorpusReferenceService.visible_to_user` is now called `for_user`.

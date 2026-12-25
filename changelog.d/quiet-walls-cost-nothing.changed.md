- **Ethical walls no longer slow down people whom no wall concerns.** With
  `WALLS_ENFORCE_WALLS` on, every list and check carried the wall conditions, even
  before the first wall was put up. A list of annotations grew from 24 to 161
  `SELECT`s, and the check whether the owner of a corpus may change an annotation in it
  went from 3 to 25 queries. `shared/services/authorization/ethical_walls.py` now asks
  first which permissions the walls take from the person and leaves the queries alone
  where that is none: 24 `SELECT`s and 4 queries. An HTTP request asks once, anything
  else once for each list and check (`shared/request_memo.py`). For people a wall does
  concern, queries stay as they were, and a check asks one more.
- The agent tools that list and search notes no longer fail when walls are on and the
  process has not looked up a content type yet. They built their query on the event loop
  (`opencontractserver/llms/tools/core_tools/notes.py`).
- `config.middleware.CurrentRequestMiddleware` is new in `MIDDLEWARE`. An install with a
  `MIDDLEWARE` of its own should add it after the authentication middleware. Without it
  every list and check asks for itself.

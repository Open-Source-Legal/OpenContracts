- `python manage.py explain_access <account> <app.Model> <pk> [action]` says whether
  someone may do something and why: the wall in the way, the creator, the public flag,
  the direct or group grant, and the same for the corpus and documents behind it
  (`shared/services/authorization/explain.py`). The answer is always the one
  `user_can` gives. For a document it also names the corpuses that show it.
- Changes refused by `BaseService.require_permission`, or by a lookup that asks for
  more than READ, are logged at INFO with the IDs of the user and the object and the
  action, and nothing else (`shared/services/authorization/__init__.py::log_denial`).

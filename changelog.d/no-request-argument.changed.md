- Services and access checks no longer take a `request=` or `context=` argument. About 450
  calls passed one so that a check could remember its answers for the request, but
  `config/middleware.py::CurrentRequestMiddleware` already says which request is being
  answered. `shared/request_memo.py::request_memo`, `deciding` and `forget_memos` now
  find it themselves, so a caller that forgot the argument no longer repeats the queries.
  WebSockets and Celery tasks do not pass the middleware and keep using `deciding()`.
  `tests/architecture/test_request_memos.py` fails if a service takes a request again.

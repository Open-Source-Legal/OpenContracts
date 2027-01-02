"""Who is behind a change of rights or a refusal, and which way they came.

``walls.AuditEvent`` names that person. Every way in says who it is: ``acting_for`` for
an HTTP request, ``acting_as`` for sockets, MCP calls and worker uploads. The signals
below pass them on with each Celery message, also from one task to the next. A task that
runs on a schedule has none. ``coming_by`` says which request, tool or task it is.

The person is looked up when rights change (``naming_the_actor``), and not before.
GraphQL and REST find out late who sent a token, most requests and tasks change no
rights, and an event loop may not run the query.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from types import SimpleNamespace
from typing import Any

from celery.signals import before_task_publish, task_postrun, task_prerun
from django.contrib.auth import get_user_model
from django.utils.functional import cached_property
from walls import audit

from opencontractserver.constants.permissioning import MAX_WAY_IN_LENGTH

ACTOR_HEADER = "audit_actor_id"

# Something with a ``user``, such as the request, or None.
_source: ContextVar[Any] = ContextVar("audit_actor_source", default=None)
_way_in: ContextVar[str] = ContextVar("audit_way_in", default="")


class _Sender:
    """Whoever queued a task."""

    def __init__(self, user_id: Any) -> None:
        self.user_id = user_id

    @cached_property
    def user(self) -> Any:
        return get_user_model().objects.filter(pk=self.user_id).first()


@contextmanager
def acting_for(source: Any) -> Iterator[None]:
    token = _source.set(source)
    try:
        yield
    finally:
        _source.reset(token)


def acting_as(user: Any) -> Any:
    """``with acting_as(user):``. ``None`` for work that nobody asked for."""
    return acting_for(SimpleNamespace(user=user))


def acting_with(token: Any) -> Any:
    """``with acting_with(token):``, for a worker and its ``CorpusAccessToken``."""
    return acting_for(SimpleNamespace(user=token.worker_account.user, auth=token))


@contextmanager
def coming_by(kind: str, name: Any) -> Iterator[None]:
    """``with coming_by("mcp", tool):``. The innermost one counts."""
    token = _way_in.set(f"{kind} {name}"[:MAX_WAY_IN_LENGTH])
    try:
        yield
    finally:
        _way_in.reset(token)


def way_in() -> str:
    return _way_in.get()


def upload_token() -> Any:
    """The ``CorpusAccessToken`` that a worker came with, if one did.

    Many people share the account of a worker, and each of them has a token of their own.
    The upload belongs to the owner of the corpus, but the ethical walls around the worker
    count (``ethical_walls.py::_whose``). Tasks that the upload starts, such as an action of
    the corpus, act for somebody else. So the token is not passed on to them.
    """
    token = getattr(_source.get(), "auth", None)
    return token if hasattr(token, "worker_account") else None


def credential() -> Any:
    """What let the person in, if it was not a login: the token of a worker, or an
    ``AutomationCredential``. Tasks are not told about either."""
    source = _source.get()
    if isinstance(source, _Sender):
        return None
    key = getattr(getattr(source, "user", None), "automation_credential", None)
    return upload_token() or key


@contextmanager
def naming_the_actor() -> Iterator[None]:
    """Around every write of a grant. ``walls.audit.actor`` in a script comes first."""
    actor = audit.current_actor() or getattr(_source.get(), "user", None)
    with audit.actor(actor):
        yield


def acting_id() -> Any:
    """The ID of the person, without looking the person up for a task."""
    source = _source.get()
    if isinstance(source, _Sender):
        return source.user_id
    return getattr(audit.current_actor() or getattr(source, "user", None), "pk", None)


@before_task_publish.connect
def _send_actor(headers: Any = None, **kwargs: Any) -> None:
    user_id = acting_id()
    if user_id is not None and headers is not None:
        headers[ACTOR_HEADER] = user_id


@task_prerun.connect
def _receive_actor(task: Any = None, **kwargs: Any) -> None:
    """Applies until the next task. An eager task runs in the context of its caller, but
    without the token of an upload, like any other task."""
    if task.request.is_eager:
        token = upload_token()
        if token is not None:
            source = SimpleNamespace(user=token.worker_account.user)
            task.request.actor_scope = _source.set(source)
    else:
        user_id = (task.request.headers or {}).get(ACTOR_HEADER)
        _source.set(None if user_id is None else _Sender(user_id))
        _way_in.set(f"task {task.name}"[:MAX_WAY_IN_LENGTH])


@task_postrun.connect
def _return_to_caller(task: Any = None, **kwargs: Any) -> None:
    scope = getattr(task.request, "actor_scope", None)
    if scope is not None:
        _source.reset(scope)

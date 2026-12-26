"""What access checks remember for the rest of one request.

Every memo lives in one attribute of the request, so there is one place to look
at and to clear. A memo must not outlive the request, and ``forget_memos`` empties
all of them when the request itself changes rights. The rights granted on single
objects have a cache of their own, which notices changes
(``grant_cache.PermissionGrantCache``).
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from types import SimpleNamespace
from typing import Any

from celery.signals import task_postrun, task_prerun

_ATTRIBUTE = "_access_memos"
_current: ContextVar[Any] = ContextVar("access_check_scope", default=None)


def request_memo(request: Any, name: str) -> dict[Any, Any]:
    """The memo called ``name``, shared by all users of ``request``.

    Keep the user in the key. Without a request the memo is empty and thrown away.
    """
    if request is None:
        return {}
    memos = getattr(request, _ATTRIBUTE, None)
    if not isinstance(memos, dict):
        memos = {}
        try:
            setattr(request, _ATTRIBUTE, memos)
        except AttributeError:  # An object that cannot carry attributes.
            return {}
    return memos.setdefault(name, {})


def forget_memos(request: Any = None) -> None:
    """Whoever changes rights calls this, so that later answers are up to date.

    Changes of grants and group membership do it by themselves (``grant_cache``), and
    so does every GraphQL mutation before it shows its result. A change that is rolled
    back, or made by a task, does not reach the memos of the request around it.
    """
    for holder in (request, current_scope()):
        getattr(holder, _ATTRIBUTE, {}).clear()


def current_scope() -> Any:
    """What access checks may remember things for, when nobody hands them a request.

    The HTTP request being answered, else the decision being made (``deciding``), else
    ``None``. Sockets and tasks can outlast a change of rights, so they get no more
    than one decision.
    """
    return _current.get()


@contextmanager
def answering(request: Any) -> Iterator[None]:
    token = _current.set(request)
    try:
        yield
    finally:
        _current.reset(token)


@contextmanager
def deciding(request: Any = None) -> Iterator[None]:
    """One list or check, however many rules it takes. Part of a request if there is one."""
    if _current.get() is not None:
        yield
        return
    with answering(request or SimpleNamespace()):
        yield


@task_prerun.connect
def _leave_request(task: Any = None, **kwargs: Any) -> None:
    """An eager task runs inside the request that queued it, and must not notice."""
    task.request.scope_token = _current.set(None)


@task_postrun.connect
def _return_to_request(task: Any = None, **kwargs: Any) -> None:
    _current.reset(task.request.scope_token)

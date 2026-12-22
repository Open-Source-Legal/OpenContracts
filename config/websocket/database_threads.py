"""Spread the blocking work of WebSockets over a small pool of threads.

``database_sync_to_async`` and the async ORM are "thread sensitive": outside a
``ThreadSensitiveContext``, asgiref runs all of it on one thread per process.
Django enters a context for each HTTP request, but Channels does not for
sockets, so one slow query delays every connected client.

The pool is fixed, rather than one thread per socket, because each thread holds
its own database connection.
"""

from __future__ import annotations

import itertools
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any, TypeVar

from asgiref.sync import ThreadSensitiveContext
from django.conf import settings
from django.db import connections

from opencontractserver.constants.websocket import WEBSOCKET_DATABASE_THREADS

T = TypeVar("T")


def _keep_connections_open() -> None:
    """Let a pool thread reuse its database connections between calls."""
    for connection in connections.all():
        connection.settings_dict = {
            **connection.settings_dict,
            "CONN_MAX_AGE": settings.WEBSOCKET_CONN_MAX_AGE,
        }


# asgiref needs single-thread executors here: a context must run its calls one
# at a time, in order, on one thread. Threads start on first use.
_next_thread = itertools.cycle(
    [
        ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix=f"websocket-db-{index}",
            initializer=_keep_connections_open,
        )
        for index in range(WEBSOCKET_DATABASE_THREADS)
    ]
).__next__


async def run_on_database_thread(awaitable: Awaitable[T]) -> T:
    """Await ``awaitable`` with its blocking work pinned to one pool thread.

    Tasks that ``awaitable`` starts must finish before it returns: asgiref
    rejects blocking calls made from a context that has exited. Wrap a task that
    has to outlive its socket in its own call.
    """
    async with ThreadSensitiveContext(executor=_next_thread()):
        return await awaitable


def pin_to_database_thread(app: Callable[..., Awaitable[Any]]):
    """ASGI middleware that pins each connection to one pool thread."""

    async def pinned(scope, receive, send):
        return await run_on_database_thread(app(scope, receive, send))

    return pinned

"""Celery worker that runs inside the server process.

The lite profile has no Redis and no worker container. Tasks are published to
Celery's in-memory broker and consumed by this worker, which runs on a thread
pool in the same process as the web server, as does the beat scheduler for the
periodic tasks. Chains, chords, countdowns and retries behave as they do on a
real broker; nothing in the task code changes.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

from celery.beat import EmbeddedService
from django.conf import settings

from opencontractserver.constants.lite import LITE_DEFAULT_WORKER_CONCURRENCY

logger = logging.getLogger(__name__)

_worker_thread: threading.Thread | None = None
_stop_worker: Callable[[], None] | None = None
_start_lock = threading.Lock()


def routed_queues(app) -> list[str]:
    """Every queue a task can be routed to: the worker must consume them all."""
    default_queue: str = app.conf.task_default_queue
    queues = {default_queue}
    routes: dict[str, dict] = settings.CELERY_TASK_ROUTES
    for route in routes.values():
        queues.add(route.get("queue", default_queue))
    schedule: dict[str, dict] = settings.CELERY_BEAT_SCHEDULE
    for entry in schedule.values():
        queues.add(entry.get("options", {}).get("queue", default_queue))
    return sorted(queues)


def start_embedded_worker() -> threading.Thread | None:
    """Start the in-process worker once; returns its thread.

    Returns ``None`` when tasks run eagerly (``LITE_TASK_MODE=eager``), where
    there is nothing to consume.
    """
    global _worker_thread, _stop_worker

    if getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False):
        logger.info("Celery tasks run eagerly; no embedded worker started.")
        return None

    with _start_lock:
        if _worker_thread is not None and _worker_thread.is_alive():
            return _worker_thread

        from config.celery_app import app

        queues = routed_queues(app)
        concurrency = getattr(
            settings, "LITE_WORKER_CONCURRENCY", LITE_DEFAULT_WORKER_CONCURRENCY
        )
        worker = app.Worker(
            pool="threads",
            concurrency=concurrency,
            queues=queues,
            loglevel=getattr(settings, "LITE_WORKER_LOG_LEVEL", "INFO"),
            # Unlimited. The thread pool acknowledges a finished task only when
            # the worker's loop comes round, every 2 seconds, so any limit is
            # also a limit on tasks per 2 seconds. Nobody else could take the
            # tasks left in the broker anyway.
            prefetch_multiplier=0,
            # A lone in-process worker has no peers to sync or gossip with.
            without_heartbeat=True,
            without_gossip=True,
            without_mingle=True,
        )
        _worker_thread = threading.Thread(
            target=worker.start, name="lite-celery-worker", daemon=True
        )
        _worker_thread.start()
        # The worker's own ``beat=True`` runs the scheduler in a forked child
        # process. A child publishes into its own copy of the in-memory
        # broker, so its tasks would never reach this worker, and it outlives
        # the server. Run the scheduler on a thread of this process instead.
        # It has to be told which scheduler: its own default ignores the setting
        # and keeps a file in the working directory, which may be read-only.
        EmbeddedService(app, thread=True, scheduler_cls=app.conf.beat_scheduler).start()

        def stop() -> None:
            # Python waits for the pool's threads before it exits. Without this
            # they would first work through everything that is queued.
            worker.pool.executor.shutdown(wait=False, cancel_futures=True)
            worker.stop()

        _stop_worker = stop
        logger.info(
            "Embedded Celery worker started (%d threads, queues: %s)",
            concurrency,
            ", ".join(queues),
        )
        return _worker_thread


def stop_embedded_worker() -> None:
    """Stop taking tasks and wait for those already running.

    What was still queued is picked up at the next start (``recovery.py``).
    """
    global _worker_thread, _stop_worker

    with _start_lock:
        stop, _worker_thread, _stop_worker = _stop_worker, None, None
    if stop is not None:
        stop()

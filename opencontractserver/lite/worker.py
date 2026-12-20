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

from celery.beat import EmbeddedService
from django.conf import settings

from opencontractserver.constants.lite import LITE_DEFAULT_WORKER_CONCURRENCY

logger = logging.getLogger(__name__)

_worker_thread: threading.Thread | None = None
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
    global _worker_thread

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
        EmbeddedService(app, thread=True).start()
        logger.info(
            "Embedded Celery worker started (%d threads, queues: %s)",
            concurrency,
            ", ".join(queues),
        )
        return _worker_thread

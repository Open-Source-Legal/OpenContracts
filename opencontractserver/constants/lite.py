"""Defaults for the single-process "lite" run profile (config/settings/lite.py)."""

# Directory (relative to the repository root) holding the SQLite database,
# uploaded media and the generated secret key when OC_LITE_DATA_DIR is unset.
LITE_DEFAULT_DATA_DIR_NAME = "lite_data"
LITE_DATABASE_FILENAME = "opencontracts.sqlite3"
LITE_SECRET_KEY_FILENAME = "secret_key"
LITE_MEDIA_DIR_NAME = "media"
LITE_MODEL_CACHE_DIR_NAME = "models"

# Seconds a connection waits for SQLite's single write lock before raising
# "database is locked". Web requests and worker threads share one writer.
LITE_SQLITE_BUSY_TIMEOUT_SECONDS = 60

# WAL lets readers run while one writer holds the lock; NORMAL is the durable
# setting SQLite recommends for WAL (fsync at checkpoints, not every commit).
LITE_SQLITE_INIT_COMMAND = "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;"

# Threads in the in-process Celery worker. Parsing and embedding are CPU-bound
# and SQLite has one writer, so more threads mostly add lock contention.
LITE_DEFAULT_WORKER_CONCURRENCY = 2

# How often (seconds) the in-memory broker is polled for new tasks. Kombu's
# default of 1s is a visible lag after every upload in an interactive app.
LITE_BROKER_POLLING_INTERVAL_SECONDS = 0.2

LITE_DEFAULT_HOST = "127.0.0.1"
LITE_DEFAULT_PORT = 8000

# Task execution modes (LITE_TASK_MODE).
LITE_TASK_MODE_WORKER = "worker"  # in-process worker thread (default)
LITE_TASK_MODE_EAGER = "eager"  # run inside the caller; for hosts without threads
LITE_TASK_MODES = (LITE_TASK_MODE_WORKER, LITE_TASK_MODE_EAGER)

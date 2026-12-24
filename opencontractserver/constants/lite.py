"""Defaults for the single-process "lite" run profile (config/settings/lite.py)."""

# Directory (relative to the repository root) holding the SQLite database,
# uploaded media and the generated secret key when OC_LITE_DATA_DIR is unset.
LITE_DEFAULT_DATA_DIR_NAME = "lite_data"
LITE_DATABASE_FILENAME = "opencontracts.sqlite3"
LITE_SECRET_KEY_FILENAME = "secret_key"
LITE_MEDIA_DIR_NAME = "media"
LITE_MODEL_CACHE_DIR_NAME = "models"
LITE_AUTHORITY_PACK_DIR_NAME = "authority_packs"
LITE_AUTHORITY_PACK_CACHE_DIR_NAME = "authority_pack_cache"
# Held for as long as a server runs on the directory (see lite/instance.py).
LITE_LOCK_FILENAME = "run_lite.lock"

# Seconds a connection waits for SQLite's single write lock before raising
# "database is locked". Web requests and worker threads share one writer.
LITE_SQLITE_BUSY_TIMEOUT_SECONDS = 60

# WAL lets readers run while one writer holds the lock; NORMAL is the durable
# setting SQLite recommends for WAL (fsync at checkpoints, not every commit).
LITE_SQLITE_INIT_COMMAND = "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;"

# Older versions cannot parse the permission queries ethical walls produce: their
# parser has a fixed stack of 100 entries.
LITE_WALLS_MIN_SQLITE_VERSION = (3, 46, 0)

# spaCy model that splits text uploads into sentences. The standard images use
# the 400 MB "lg" model; this one is 12 MB (pinned in requirements/lite.txt).
LITE_SENTENCE_MODEL = "en_core_web_sm"

# Threads in the in-process Celery worker. Parsing and embedding are CPU-bound
# and SQLite has one writer, so more threads mostly add lock contention.
LITE_DEFAULT_WORKER_CONCURRENCY = 2

# How often (seconds) the in-memory broker is polled for new tasks. Kombu's
# default of 1s is a visible lag after every upload in an interactive app.
LITE_BROKER_POLLING_INTERVAL_SECONDS = 0.2

LITE_DEFAULT_HOST = "127.0.0.1"
LITE_DEFAULT_PORT = 8000

# Hosts the server always answers to. The container's health check and the
# desktop shell reach it over loopback whatever DJANGO_ALLOWED_HOSTS says.
LITE_LOOPBACK_HOSTS = ("localhost", "127.0.0.1")

# Django's admin site. Not "admin/": the frontend has its own pages there
# (/admin/settings, /admin/agents, ...) and shares this origin.
LITE_DEFAULT_ADMIN_URL = "django-admin/"

# How long a signed media URL works. The expiry is rounded up to a multiple of
# this, so a file keeps one URL for the whole period (browsers can cache it) and
# a URL is valid for between one and two periods.
LITE_MEDIA_URL_LIFETIME_SECONDS = 12 * 60 * 60

# Django's in-memory cache drops a third of its entries at 300 by default. Here
# it also holds the rate-limit counters and locks that Redis holds elsewhere.
LITE_CACHE_MAX_ENTRIES = 50_000

# Task execution modes (LITE_TASK_MODE).
LITE_TASK_MODE_WORKER = "worker"  # in-process worker thread (default)
LITE_TASK_MODE_EAGER = "eager"  # run inside the caller; for hosts without threads
LITE_TASK_MODES = (LITE_TASK_MODE_WORKER, LITE_TASK_MODE_EAGER)

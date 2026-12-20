"""Single-process "lite" run profile.

One Python process, no other services: SQLite instead of PostgreSQL + pgvector,
in-process replacements for everything Redis does (cache, channel layer, Celery
broker), the Warp-Ingest parser and an ONNX embedder imported as libraries
instead of called as sidecar containers, and the built frontend served by
Django. It is the building block for a single container, a desktop (Electron)
shell or any other host that can run one Python process.

Start it with ``python manage.py run_lite``; see
``docs/configuration/lite_profile.md`` for what each switch replaces and the
profile's limits.
"""

import os
from pathlib import Path

from django.core.management.utils import get_random_secret_key

from opencontractserver.constants.embeddings import LOCAL_ONNX_EMBEDDER_PATH
from opencontractserver.constants.lite import (
    LITE_BROKER_POLLING_INTERVAL_SECONDS,
    LITE_DATABASE_FILENAME,
    LITE_DEFAULT_DATA_DIR_NAME,
    LITE_DEFAULT_WORKER_CONCURRENCY,
    LITE_MEDIA_DIR_NAME,
    LITE_MODEL_CACHE_DIR_NAME,
    LITE_SECRET_KEY_FILENAME,
    LITE_SQLITE_BUSY_TIMEOUT_SECONDS,
    LITE_SQLITE_INIT_COMMAND,
    LITE_TASK_MODE_EAGER,
    LITE_TASK_MODE_WORKER,
    LITE_TASK_MODES,
)

# base.py requires a DATABASE_URL during import; DATABASES is replaced below.
os.environ.setdefault("DATABASE_URL", "sqlite:///unused-by-the-lite-profile")

from .base import *  # noqa: E402,F401,F403
from .base import (  # noqa: E402
    INSTALLED_APPS,
    PREFERRED_PARSERS,
    ROOT_DIR,
    SECURE_CSP_DIRECTIVES,
    STORAGES,
    env,
)

# DATA DIRECTORY
# ------------------------------------------------------------------------------
# Everything the profile persists lives here: point a container volume or a
# desktop app's user-data folder at it.
LITE_DATA_DIR = Path(
    env.str("OC_LITE_DATA_DIR", default=str(ROOT_DIR / LITE_DEFAULT_DATA_DIR_NAME))
).resolve()
LITE_DATA_DIR.mkdir(parents=True, exist_ok=True)

# GENERAL
# ------------------------------------------------------------------------------
DEBUG = env.bool("DJANGO_DEBUG", False)


def _persistent_secret_key() -> str:
    """Generate the secret key on first run and keep it with the data.

    Stored pipeline secrets are encrypted with it, so it has to survive
    restarts; a desktop user should not have to invent one.
    """
    key_file = LITE_DATA_DIR / LITE_SECRET_KEY_FILENAME
    if not key_file.exists():
        key_file.write_text(get_random_secret_key())
        key_file.chmod(0o600)
    return key_file.read_text().strip()


SECRET_KEY = env("DJANGO_SECRET_KEY", default="") or _persistent_secret_key()

INSTALLED_APPS = [*INSTALLED_APPS, "opencontractserver.lite"]
ROOT_URLCONF = "opencontractserver.lite.urls"

# DATABASE (replaces the postgres container)
# ------------------------------------------------------------------------------
DATABASES = {
    "default": {
        "ENGINE": "opencontractserver.lite.db",
        "NAME": env.str(
            "OC_LITE_DATABASE", default=str(LITE_DATA_DIR / LITE_DATABASE_FILENAME)
        ),
        "ATOMIC_REQUESTS": True,
        "OPTIONS": {
            # Take the write lock when a transaction begins instead of on its
            # first write: a deferred transaction that reads and then writes
            # fails with "database is locked" as soon as another connection
            # has written in between, without waiting for the timeout.
            "transaction_mode": "IMMEDIATE",
            "timeout": LITE_SQLITE_BUSY_TIMEOUT_SECONDS,
            "init_command": LITE_SQLITE_INIT_COMMAND,
        },
    }
}

# Tests build their database the way the bootstrap does (from the models), and
# the base settings' test runner manages PostgreSQL connections.
# The explicit in-memory name keeps pytest-django from deriving a per-worker
# file name out of the data directory path under pytest-xdist.
DATABASES["default"]["TEST"] = {"MIGRATE": False, "NAME": ":memory:"}
TEST_RUNNER = "django.test.runner.DiscoverRunner"

# CACHE, CHANNEL LAYER, TASK QUEUE (replace the redis container)
# ------------------------------------------------------------------------------
CACHES = {
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
}

CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "opencontractserver.lite.channel_layer.ThreadSafeInMemoryChannelLayer",
    },
}

LITE_TASK_MODE = env.str("LITE_TASK_MODE", default=LITE_TASK_MODE_WORKER).lower()
if LITE_TASK_MODE not in LITE_TASK_MODES:
    raise ValueError(
        f"Invalid LITE_TASK_MODE: {LITE_TASK_MODE}. "
        f"Must be one of: {', '.join(LITE_TASK_MODES)}"
    )
LITE_WORKER_CONCURRENCY = env.int(
    "LITE_WORKER_CONCURRENCY", default=LITE_DEFAULT_WORKER_CONCURRENCY
)
LITE_WORKER_LOG_LEVEL = env.str("LITE_WORKER_LOG_LEVEL", default="INFO")

CELERY_BROKER_URL = "memory://"
CELERY_RESULT_BACKEND = "cache+memory://"
CELERY_BROKER_TRANSPORT_OPTIONS = {
    "polling_interval": LITE_BROKER_POLLING_INTERVAL_SECONDS,  # type: ignore[dict-item]
}
CELERY_TASK_ALWAYS_EAGER = LITE_TASK_MODE == LITE_TASK_MODE_EAGER

# PIPELINE (replaces the parser and embedder containers)
# ------------------------------------------------------------------------------
_PDF_MIME_TYPE = "application/pdf"
PREFERRED_PARSERS = {
    **PREFERRED_PARSERS,
    _PDF_MIME_TYPE: (
        "opencontractserver.pipeline.parsers.warp_ingest_local_parser."
        "WarpIngestLocalParser"
    ),
}

# Warp-Ingest fans page rendering out to a pool of spawned processes by
# default. This profile is one process (and a frozen desktop build or a
# WebAssembly host cannot spawn more), so parse serially unless told otherwise.
os.environ.setdefault("WARP_FE_WORKERS", "1")

DEFAULT_EMBEDDER = env.str("LITE_EMBEDDER", default=LOCAL_ONNX_EMBEDDER_PATH)
PREFERRED_EMBEDDERS = {
    mime_type: DEFAULT_EMBEDDER for mime_type in PREFERRED_EMBEDDERS  # noqa: F405
}
# Where the in-process embedder keeps its downloaded model.
LOCAL_EMBEDDER_CACHE_DIR = env.str(
    "LOCAL_EMBEDDER_CACHE_DIR", default=str(LITE_DATA_DIR / LITE_MODEL_CACHE_DIR_NAME)
)

# STORAGE AND STATIC FILES (replace object storage and the frontend container)
# ------------------------------------------------------------------------------
MEDIA_ROOT = str(LITE_DATA_DIR / LITE_MEDIA_DIR_NAME)
SERVE_MEDIA_WITHOUT_DEBUG = True

# Serve admin/static assets straight from the app directories: no collectstatic
# step and no manifest to build before the first start.
STORAGES = {
    **STORAGES,
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}
WHITENOISE_USE_FINDERS = True

# The built single-page frontend (``yarn build`` output). Served by
# opencontractserver/lite/views.py; when the directory is missing the API and
# admin still work and the root URL explains how to add it.
LITE_FRONTEND_DIR = Path(
    env.str("OC_LITE_FRONTEND_DIR", default=str(ROOT_DIR / "frontend" / "dist"))
)

# Frontend feature flag (REACT_APP_ALLOW_IMPORTS): show the corpus import UI.
LITE_FRONTEND_ALLOW_IMPORTS = env.bool("LITE_FRONTEND_ALLOW_IMPORTS", default=True)

# SECURITY
# ------------------------------------------------------------------------------
# The frontend and the API share one origin here, so the websocket connects to
# the same host. Older browsers do not treat 'self' as covering ws://.
_csp = SECURE_CSP_DIRECTIVES.copy()
_csp["connect-src"] = list(_csp.get("connect-src", ["'self'"])) + [
    "ws://localhost:*",
    "ws://127.0.0.1:*",
]
# The frontend's index.html loads its typefaces from Google Fonts. Behind the
# frontend container that page is not subject to Django's CSP; here it is.
# Offline, the request simply fails and the UI falls back to system fonts.
_csp["style-src"] = list(_csp["style-src"]) + ["https://fonts.googleapis.com"]
_csp["font-src"] = list(_csp["font-src"]) + ["https://fonts.gstatic.com"]
SECURE_CSP_DIRECTIVES = _csp

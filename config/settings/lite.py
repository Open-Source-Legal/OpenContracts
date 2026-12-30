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
import tempfile
from pathlib import Path

from django.core.management.utils import get_random_secret_key

from opencontractserver.constants.embeddings import LOCAL_ONNX_EMBEDDER_PATH
from opencontractserver.constants.lite import (
    LITE_AUTHORITY_PACK_CACHE_DIR_NAME,
    LITE_AUTHORITY_PACK_DIR_NAME,
    LITE_BROKER_POLLING_INTERVAL_SECONDS,
    LITE_CACHE_MAX_ENTRIES,
    LITE_DATABASE_FILENAME,
    LITE_DEFAULT_ADMIN_URL,
    LITE_DEFAULT_DATA_DIR_NAME,
    LITE_DEFAULT_WORKER_CONCURRENCY,
    LITE_LOOPBACK_HOSTS,
    LITE_MEDIA_DIR_NAME,
    LITE_MODEL_CACHE_DIR_NAME,
    LITE_SECRET_KEY_FILENAME,
    LITE_SENTENCE_MODEL,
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
    ALLOWED_HOSTS,
    AUTHORITY_PACK_PATHS,
    AUTHORITY_PACK_ROOTS,
    INSTALLED_APPS,
    PIPELINE_SETTINGS,
    PREFERRED_PARSERS,
    ROOT_DIR,
    SECURE_CSP_DIRECTIVES,
    STORAGES,
    env,
)


def _absolute(path: str | Path) -> str:
    """``path`` as seen from here: ``run_lite`` changes the working directory."""
    return str(Path(path).resolve())


# DATA DIRECTORY
# ------------------------------------------------------------------------------
# Everything the profile persists lives here: point a container volume or a
# desktop app's user-data folder at it.
LITE_DATA_DIR = Path(
    env.str("OC_LITE_DATA_DIR", default=str(ROOT_DIR / LITE_DEFAULT_DATA_DIR_NAME))
).resolve()
# It holds the documents and the secret key: keep other local accounts out.
LITE_DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)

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
        # Written aside (mkstemp creates it readable by the owner only) and
        # moved into place, so the key is never readable by others and a
        # crash cannot leave a half-written one behind.
        handle, partial = tempfile.mkstemp(dir=LITE_DATA_DIR)
        with os.fdopen(handle, "w") as stream:
            stream.write(get_random_secret_key())
        os.replace(partial, key_file)
    return key_file.read_text().strip()


SECRET_KEY = env("DJANGO_SECRET_KEY", default="") or _persistent_secret_key()

ALLOWED_HOSTS = [*dict.fromkeys([*ALLOWED_HOSTS, *LITE_LOOPBACK_HOSTS])]

INSTALLED_APPS = [*INSTALLED_APPS, "opencontractserver.lite"]
ROOT_URLCONF = "opencontractserver.lite.urls"
ADMIN_URL = env.str("DJANGO_ADMIN_URL", default=LITE_DEFAULT_ADMIN_URL)

# DATABASE (replaces the postgres container)
# ------------------------------------------------------------------------------
DATABASES = {
    "default": {
        "ENGINE": "opencontractserver.lite.db",
        "NAME": _absolute(
            env.str(
                "OC_LITE_DATABASE",
                default=str(LITE_DATA_DIR / LITE_DATABASE_FILENAME),
            )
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
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "OPTIONS": {"MAX_ENTRIES": LITE_CACHE_MAX_ENTRIES},
    },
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
# The worker is a guest in the server process: by default it would replace the
# process's log handlers with its own and redirect its stdout into them.
CELERY_WORKER_HIJACK_ROOT_LOGGER = False
CELERY_WORKER_REDIRECT_STDOUTS = False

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

PIPELINE_SETTINGS = {
    **PIPELINE_SETTINGS,
    "opencontractserver.pipeline.parsers.oc_text_parser.TxtParser": {
        "chunkers": [{"name": "sentence", "model": LITE_SENTENCE_MODEL}],
    },
}

# Warp-Ingest fans page rendering out to a pool of spawned processes by
# default. This profile is one process (and a frozen desktop build or a
# WebAssembly host cannot spawn more), so parse serially unless told otherwise.
os.environ.setdefault("WARP_FE_WORKERS", "1")

# NLTK, which Warp-Ingest uses, reads this list of folders when it is imported.
if os.environ.get("NLTK_DATA"):
    os.environ["NLTK_DATA"] = os.pathsep.join(
        _absolute(folder)
        for folder in os.environ["NLTK_DATA"].split(os.pathsep)
        if folder
    )

DEFAULT_EMBEDDER = env.str("LITE_EMBEDDER", default=LOCAL_ONNX_EMBEDDER_PATH)
PREFERRED_EMBEDDERS = {
    mime_type: DEFAULT_EMBEDDER for mime_type in PREFERRED_EMBEDDERS  # noqa: F405
}
# Lite has no Gotenberg service, so conversion is opt-in here.
DEFAULT_FILE_CONVERTER = env.str("DEFAULT_FILE_CONVERTER", default="")

# Where the in-process embedder keeps its downloaded model.
LOCAL_EMBEDDER_CACHE_DIR = _absolute(
    env.str(
        "LOCAL_EMBEDDER_CACHE_DIR",
        default=str(LITE_DATA_DIR / LITE_MODEL_CACHE_DIR_NAME),
    )
)
# Read-only folder with the default model, which an installed app brings along.
# Other models are still downloaded into the folder above.
_bundled_embedder = env.str("LOCAL_EMBEDDER_BUNDLED_DIR", default="")
LOCAL_EMBEDDER_BUNDLED_DIR = _absolute(_bundled_embedder) if _bundled_embedder else None

# STORAGE AND STATIC FILES (replace object storage and the frontend container)
# ------------------------------------------------------------------------------
MEDIA_ROOT = str(LITE_DATA_DIR / LITE_MEDIA_DIR_NAME)
MEDIA_URL = "/media/"

# base.py keeps these beside the code and in /tmp. An installed desktop app's
# folder is read-only, and Windows has no /tmp.
AUTHORITY_PACK_INSTALL_DIR = _absolute(
    env.str(
        "AUTHORITY_PACK_INSTALL_DIR",
        default=str(LITE_DATA_DIR / LITE_AUTHORITY_PACK_DIR_NAME),
    )
)
AUTHORITY_PACK_CACHE_DIR = _absolute(
    env.str(
        "AUTHORITY_PACK_CACHE_DIR",
        default=str(LITE_DATA_DIR / LITE_AUTHORITY_PACK_CACHE_DIR_NAME),
    )
)
AUTHORITY_PACK_PATHS = [_absolute(path) for path in AUTHORITY_PACK_PATHS]
AUTHORITY_PACK_ROOTS = [_absolute(path) for path in AUTHORITY_PACK_ROOTS]

# Files are served by opencontractserver/lite/views.py to whoever holds a signed
# URL, which is how object storage serves them in production.
#
# Admin/static assets come straight from the app directories: no collectstatic
# step and no manifest to build before the first start.
STORAGES = {
    **STORAGES,
    "default": {"BACKEND": "opencontractserver.lite.media.SignedMediaStorage"},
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
).resolve()

# Frontend feature flag (REACT_APP_ALLOW_IMPORTS): show the corpus import UI.
LITE_FRONTEND_ALLOW_IMPORTS = env.bool("LITE_FRONTEND_ALLOW_IMPORTS", default=True)

# Draw maps on OpenStreetMap's tiles. Fetching them tells OpenStreetMap which area
# a map shows; without them its places are on an empty background.
LITE_MAP_TILES = env.bool("LITE_MAP_TILES", default=True)

# TELEMETRY
# ------------------------------------------------------------------------------
# Off unless asked for: people keep confidential documents on their own machine.
TELEMETRY_ENABLED = env.bool("TELEMETRY_ENABLED", default=False)

# SECURITY
# ------------------------------------------------------------------------------
# Set when a reverse proxy terminates TLS in front of the server and sets
# X-Forwarded-Proto. Without it, file URLs would point at http://.
if env.bool("LITE_BEHIND_TLS_PROXY", default=False):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True

# The frontend and the API share one origin here, so the websocket connects to
# the same host. Older browsers do not treat 'self' as covering ws://.
_csp = SECURE_CSP_DIRECTIVES.copy()
_csp["connect-src"] = list(_csp.get("connect-src", ["'self'"])) + [
    "ws://localhost:*",
    "ws://127.0.0.1:*",
    # PDF.js fetches a document that is opened in a corpus from the browser's
    # copy (getCachedPDFUrl in cachedRest.ts), which has a blob: address.
    "blob:",
]
# The Word viewer (docxodus) is WebAssembly. This allows that, and not eval().
_csp["script-src"] = list(_csp["script-src"]) + ["'wasm-unsafe-eval'"]
# The map's tiles: MAP_TILE_URL_TEMPLATE in the frontend's constants.ts.
if LITE_MAP_TILES:
    _csp["img-src"] = list(_csp["img-src"]) + ["https://*.tile.openstreetmap.org"]
# The frontend's index.html loads its typefaces from Google Fonts. Behind the
# frontend container that page is not subject to Django's CSP; here it is.
# Offline, the request simply fails and the UI falls back to system fonts.
_csp["style-src"] = list(_csp["style-src"]) + ["https://fonts.googleapis.com"]
_csp["font-src"] = list(_csp["font-src"]) + ["https://fonts.gstatic.com"]
SECURE_CSP_DIRECTIVES = _csp

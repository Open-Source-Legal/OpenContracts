"""
With these settings, tests run faster.
"""

from opencontractserver.constants.permissioning import AUDIT_MAINTENANCE

from .base import *  # noqa
from .base import env

# The test stack runs no Gotenberg service, so conversion is opt-in here.
DEFAULT_FILE_CONVERTER = env.str("DEFAULT_FILE_CONVERTER", default="")

# GENERAL
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#secret-key
SECRET_KEY = env(
    "DJANGO_SECRET_KEY",
    default="q1JMhn0BHYv6DB4QTeSuvO06R3cMWn362D3DJhnNqSO3CO9z4aMbPqPgd8yKUNf8",
)

# Browser E2E
# ------------------------------------------------------------------------------
# Full-stack browser tests may bind Vite to an isolated, non-default port.
# Trust only the exact origin explicitly supplied by that test runtime.
_E2E_FRONTEND_ORIGIN = env("E2E_FRONTEND_ORIGIN", default="").strip().rstrip("/")
if _E2E_FRONTEND_ORIGIN:
    CORS_ALLOWED_ORIGINS = list(  # noqa: F405
        dict.fromkeys([*CORS_ALLOWED_ORIGINS, _E2E_FRONTEND_ORIGIN])  # noqa: F405
    )
    CSRF_TRUSTED_ORIGINS = list(  # noqa: F405
        dict.fromkeys([*CSRF_TRUSTED_ORIGINS, _E2E_FRONTEND_ORIGIN])  # noqa: F405
    )

# Database
# ------------------------------------------------------------------------------
# Update database connection settings for tests
DATABASES["default"]["CONN_MAX_AGE"] = 0  # Disable connection pooling
WEBSOCKET_CONN_MAX_AGE = 0  # An open connection would block dropping the database
DATABASES["default"]["CONN_HEALTH_CHECKS"] = True
DATABASES["default"]["OPTIONS"] = {
    **DATABASES["default"].get("OPTIONS", {}),
    "connect_timeout": 10,
    "keepalives": 1,
    "keepalives_idle": 30,
    "keepalives_interval": 5,
    "keepalives_count": 5,
    # Tests empty the audit trail between steps. Its guard has a test of its own
    # (``tests/permissioning/test_refused_reads.py``).
    "options": f"-c {AUDIT_MAINTENANCE}=on",
}
DATABASES["default"]["TEST"] = {
    **DATABASES["default"].get("TEST", {}),
    # pytest-xdist creates worker-specific databases automatically (test_db_gw0, test_db_gw1, etc.)
}

# PASSWORDS
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#password-hashers
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

# TEMPLATES
# ------------------------------------------------------------------------------
TEMPLATES[-1]["OPTIONS"]["loaders"] = [  # type: ignore[index] # noqa F405
    (
        "django.template.loaders.cached.Loader",
        [
            "django.template.loaders.filesystem.Loader",
            "django.template.loaders.app_directories.Loader",
        ],
    )
]

# EMAIL
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#email-backend
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"

# Celery
# ------------------------------------------------------------------------------
CELERY_TASK_ALWAYS_EAGER = True
CELERY_TASK_EAGER_PROPAGATES = True
CELERY_BROKER_URL = "memory://"
CELERY_RESULT_BACKEND = "cache"
CELERY_CACHE_BACKEND = "memory"

# Need these values for testing (even though they are not used)
# https://django-storages.readthedocs.io/en/latest/#installation
INSTALLED_APPS += ["storages"]  # noqa F405
# https://django-storages.readthedocs.io/en/latest/backends/amazon-S3.html#settings
AWS_ACCESS_KEY_ID = env("AWS_ACCESS_KEY_ID", default="dummy-key")
# https://django-storages.readthedocs.io/en/latest/backends/amazon-S3.html#settings
AWS_SECRET_ACCESS_KEY = env("AWS_SECRET_ACCESS_KEY", default="dummy-secret")
# https://django-storages.readthedocs.io/en/latest/backends/amazon-S3.html#settings
AWS_STORAGE_BUCKET_NAME = env("AWS_STORAGE_BUCKET_NAME", default="dummy-bucket")
# https://django-storages.readthedocs.io/en/latest/backends/amazon-S3.html#settings
AWS_QUERYSTRING_AUTH = True
# DO NOT change these unless you know what you're doing.
_AWS_EXPIRY = 60 * 60 * 24 * 7
# https://django-storages.readthedocs.io/en/latest/backends/amazon-S3.html#settings
AWS_S3_OBJECT_PARAMETERS = {
    "CacheControl": f"max-age={_AWS_EXPIRY}, s-maxage={_AWS_EXPIRY}, must-revalidate"
}
# https://django-storages.readthedocs.io/en/latest/backends/amazon-S3.html#settings
AWS_S3_REGION_NAME = env("AWS_S3_REGION_NAME", default=None)
# https://django-storages.readthedocs.io/en/latest/backends/amazon-S3.html#cloudfront
AWS_S3_CUSTOM_DOMAIN = env("AWS_S3_CUSTOM_DOMAIN", default=None)
aws_s3_domain = AWS_S3_CUSTOM_DOMAIN or f"{AWS_STORAGE_BUCKET_NAME}.s3.amazonaws.com"

# Test redis setup
CHANNEL_LAYERS = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}

# Cache configuration for tests
# Use LocMemCache for tests to ensure proper isolation between test methods
# Note: This means rate limiting tests won't test Redis integration, but they will
# test the rate limiting logic correctly
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "unique-test-cache",
    }
}

# Rate limiting
# ------------------------------------------------------------------------------
# Disable rate limiting by default in tests for performance
# Individual tests can enable it with @override_settings(RATELIMIT_DISABLE=False)
RATELIMIT_DISABLE = True

# STORAGES
# ------------------------------------------------------------------------------
# Use simple static files storage that doesn't require manifest
# This avoids "Missing staticfiles manifest entry" errors in admin tests
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}

# Media files stored on the local filesystem (above) are served by Django
# itself in this environment — there's no S3/GCS/nginx in front, and DEBUG is
# False so the ``static()`` helper in config/urls.py no-ops. Without this the
# E2E browser can never fetch any /media/ URL (document files, thumbnails,
# the Readme.CAML article body), it just 404s. See config/urls.py.
SERVE_MEDIA_WITHOUT_DEBUG = True

# Telemetry
# ------------------------------------------------------------------------------
# Explicitly disable telemetry in tests to prevent polluting PostHog with test data
MODE = "TEST"
TELEMETRY_ENABLED = False

# Corpus auto-branding
# ------------------------------------------------------------------------------
# Disabled by default so corpus creation in the suite never dispatches the
# branding task (which would call the LLM agent + image API under
# CELERY_TASK_ALWAYS_EAGER). Branding tests opt back in with
# ``@override_settings(CORPUS_AUTO_BRANDING_ENABLED=True)`` and mock the
# external calls.
CORPUS_AUTO_BRANDING_ENABLED = False
# Also force the logo image API off by default: a branding test that opts the
# feature back in still must never hit the real OpenAI Images endpoint if an
# ``OPENAI_API_KEY`` happens to be present in CI. Tests that exercise the AI
# logo path mock it explicitly; everything else falls back to the PIL monogram.
CORPUS_LOGO_GENERATION_ENABLED = False

# Embedder settings for tests
# ------------------------------------------------------------------------------
# Use fast TestEmbedder by default for all tests. This avoids HTTP calls to
# the vector-embedder microservice and makes tests run ~2x faster.
#
# Integration tests that need to verify actual service connectivity should
# explicitly instantiate the real embedder class (e.g., MicroserviceEmbedder).
#
# Intentionally env-overridable: benchmark runs via the test.yml compose
# stack (see opencontractserver/benchmarks/) need to swap in a real embedder
# at runtime without editing settings.
#
# Footgun guard (issue #1410): the override only takes effect when the
# explicit ``BENCHMARK_MODE`` env var is also set. Without this guard, any
# stray ``DEFAULT_EMBEDDER`` value in CI's environment would silently push
# the regular test suite onto a real embedder and start making live
# network calls. Forcing operators to set ``BENCHMARK_MODE=1`` makes the
# escape hatch deliberate.
_OC_TEST_EMBEDDER_DEFAULT = (
    "opencontractserver.pipeline.embedders.test_embedder.TestEmbedder"
)
if env.bool("BENCHMARK_MODE", default=False):
    DEFAULT_EMBEDDER = env("DEFAULT_EMBEDDER", default=_OC_TEST_EMBEDDER_DEFAULT)
else:
    DEFAULT_EMBEDDER = _OC_TEST_EMBEDDER_DEFAULT

# Authority packs
# ------------------------------------------------------------------------------
# The install dir is an implicit pack DISCOVERY root (``authority_pack_dirs()``
# scans it like any bundle root), and its default — ``ROOT_DIR/.authority_packs``
# — is a real fetch cache on any machine where someone has run
# ``install_authority_pack``. Inheriting that default made every test that
# touches pack discovery depend on what that developer happened to have
# installed: the sideload tests' exact-set assertions failed locally while
# passing in CI, and the SSRF allowlist union, pack catalog, and in-pack provider
# imports were all silently environment-dependent in the same way.
#
# Pinned here to a path that does not exist, so the third discovery source
# contributes nothing unless a test opts in with ``override_settings``. Tests
# that exercise the install dir already point it at their own tmpdir.
AUTHORITY_PACK_INSTALL_DIR = str(ROOT_DIR / ".authority_packs_test")  # noqa: F405

# Auth0 settings for tests
# ------------------------------------------------------------------------------
# These are required for importing Auth0 modules even if USE_AUTH0 is False.
# They are only used if USE_AUTH0 is True in the test environment.
AUTH0_CLIENT_ID = env("AUTH0_CLIENT_ID", default="test-client-id")
AUTH0_API_AUDIENCE = env("AUTH0_API_AUDIENCE", default="test-audience")
AUTH0_DOMAIN = env("AUTH0_DOMAIN", default="test.auth0.com")
AUTH0_M2M_MANAGEMENT_API_SECRET = env(
    "AUTH0_M2M_MANAGEMENT_API_SECRET", default="test-secret"
)
AUTH0_M2M_MANAGEMENT_API_ID = env("AUTH0_M2M_MANAGEMENT_API_ID", default="test-api-id")
AUTH0_M2M_MANAGEMENT_GRANT_TYPE = env(
    "AUTH0_M2M_MANAGEMENT_GRANT_TYPE", default="client_credentials"
)

# Silence the AUTH0_SUPERUSER_SUB_ALLOWLIST emptiness warning during tests.
# Individual tests that exercise the allowlist behaviour override
# ``AUTH0_SUPERUSER_SUB_ALLOWLIST`` explicitly via ``override_settings``; the
# system check is only useful at production startup.
#
# Note: ``TestAuth0SuperuserAllowlistSystemCheck`` calls
# ``check_auth0_superuser_allowlist`` directly rather than going through
# Django's check runner, so it bypasses this silencing and verifies the
# warning is emitted under USE_AUTH0=True with an empty allowlist. The
# silencing here only suppresses the warning during normal test startup.
SILENCED_SYSTEM_CHECKS = ["users.W001", "users.E001"]

# Pure registry/grammar tests use filesystem fixtures without database access.
# Managed activation tests enable shared version discovery explicitly.
AUTHORITY_PACK_MANAGED_DISCOVERY = False

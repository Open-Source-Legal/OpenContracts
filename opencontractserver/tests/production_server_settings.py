"""Production settings, for the servers that test_production_servers starts.

Everything a request depends on (connection lifetime, HTTPS handling,
middleware) comes from the real production module. ``collectfasta`` only speeds
up ``collectstatic`` and is not installed in the test image.
"""

from config.settings.production import INSTALLED_APPS as _PRODUCTION_APPS
from config.settings.production import *  # noqa: F401, F403

INSTALLED_APPS = [app for app in _PRODUCTION_APPS if app != "collectfasta"]

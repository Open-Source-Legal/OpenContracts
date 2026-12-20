"""Runtime configuration for Django Walls.

Every option is read lazily from ``django.conf.settings`` so that
``override_settings`` and ``mock.patch("walls.conf.settings.<NAME>", ...)``
both work.  For each option the ``WALLS_<NAME>`` setting wins; the
``GUARDIAN_<NAME>`` setting is honoured as a fallback so a project that is
migrating from django-guardian does not have to rename anything on day one.

Usage mirrors django-guardian::

    from walls.conf import settings as walls_settings

    if walls_settings.AUTO_PREFETCH:
        ...
"""

from __future__ import annotations

import sys
from typing import Any

from django.conf import settings as django_settings
from django.core.exceptions import ImproperlyConfigured

_UNSET: Any = object()

# name -> default. Looked up as WALLS_<name>, then GUARDIAN_<name>.
_DEFAULTS: dict[str, Any] = {
    # --- django-guardian compatible options --------------------------------
    "RENDER_403": False,
    "TEMPLATE_403": "403.html",
    "RAISE_403": False,
    "RENDER_404": False,
    "TEMPLATE_404": "404.html",
    "RAISE_404": False,
    "GET_INIT_ANONYMOUS_USER": "walls.management.get_init_anonymous_user",
    "MONKEY_PATCH_USER": True,
    "MONKEY_PATCH_GROUP": True,
    "GET_CONTENT_TYPE": "walls.ctypes.get_default_content_type",
    "AUTO_PREFETCH": False,
    "ANONYMOUS_USER_CACHE_TTL": 0,
    "USER_OBJ_PERMS_MODEL": "walls.UserObjectPermission",
    "GROUP_OBJ_PERMS_MODEL": "walls.GroupObjectPermission",
    # --- Django Walls options ----------------------------------------------
    # Master switch for ethical walls. When False, walls are stored but never
    # consulted by any check or queryset helper.
    "ENFORCE_WALLS": True,
    # Ethical walls bind superusers too unless this is switched on.
    "SUPERUSER_BYPASSES_WALLS": False,
    # Record every wall change in ``walls.AuditEvent``.
    "AUDIT_WALLS": True,
    # Record every object-permission grant / revocation in ``walls.AuditEvent``.
    # Off by default: it adds one INSERT per grant on write-heavy paths.
    "AUDIT_GRANTS": False,
}

# Values a guardian project may have set explicitly that name guardian's own
# modules. They are translated to the equivalent Walls object.
_GUARDIAN_PATHS = {
    "guardian.management.get_init_anonymous_user": "walls.management.get_init_anonymous_user",
    "guardian.ctypes.get_default_content_type": "walls.ctypes.get_default_content_type",
    "guardian.UserObjectPermission": "walls.UserObjectPermission",
    "guardian.GroupObjectPermission": "walls.GroupObjectPermission",
}

_BOOLEAN_OPTIONS = ("MONKEY_PATCH_USER", "MONKEY_PATCH_GROUP")


def _lookup(name: str) -> Any:
    for prefix in ("WALLS_", "GUARDIAN_"):
        value = getattr(django_settings, prefix + name, _UNSET)
        if value is not _UNSET:
            if isinstance(value, str):
                value = _GUARDIAN_PATHS.get(value, value)
            return value
    return _DEFAULTS[name]


def _anonymous_user_name() -> str | None:
    """``ANONYMOUS_USER_NAME`` is un-prefixed, exactly as in django-guardian.

    ``None`` disables the anonymous-user row entirely.
    """
    for name in ("ANONYMOUS_USER_NAME", "ANONYMOUS_DEFAULT_USERNAME_VALUE"):
        value = getattr(django_settings, name, _UNSET)
        if value is not _UNSET:
            return value
    return "AnonymousUser"


def __getattr__(name: str) -> Any:
    if name == "ANONYMOUS_USER_NAME":
        return _anonymous_user_name()
    if name in _DEFAULTS:
        value = _lookup(name)
        if name in _BOOLEAN_OPTIONS and value not in (True, False):
            raise ImproperlyConfigured(f"WALLS_{name} must be either True or False")
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted([*_DEFAULTS, "ANONYMOUS_USER_NAME", "check_configuration"])


def check_configuration() -> None:
    """Reject mutually exclusive options. Called from ``WallsConfig.ready``."""
    if hasattr(django_settings, "GUARDIAN_MONKEY_PATCH") or hasattr(
        django_settings, "WALLS_MONKEY_PATCH"
    ):
        raise ImproperlyConfigured(
            "MONKEY_PATCH is not a Walls setting. Use WALLS_MONKEY_PATCH_USER "
            "and WALLS_MONKEY_PATCH_GROUP instead."
        )
    this = sys.modules[__name__]  # so that patched values are honoured too
    if this.RENDER_403 and this.RAISE_403:
        raise ImproperlyConfigured(
            "Cannot use both RENDER_403 and RAISE_403 - only one may be True"
        )
    if this.RENDER_404 and this.RAISE_404:
        raise ImproperlyConfigured(
            "Cannot use both RENDER_404 and RAISE_404 - only one may be True"
        )

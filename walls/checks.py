"""System checks."""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.core.checks import Tags, Warning, register

BACKEND = "walls.backends.ObjectPermissionBackend"


@register(Tags.compatibility)
def check_settings(app_configs: Any, **kwargs: Any) -> list:
    issues = []
    if BACKEND not in settings.AUTHENTICATION_BACKENDS:
        issues.append(
            Warning(
                "The Walls authentication backend is not installed, so "
                "user.has_perm(perm, obj) ignores object permissions and walls.",
                hint=f"Add '{BACKEND}' to AUTHENTICATION_BACKENDS.",
                id="walls.W001",
            )
        )
    if "guardian" in settings.INSTALLED_APPS:
        issues.append(
            Warning(
                "'guardian' and 'walls' are both installed. They keep separate "
                "tables, so grants made through one are invisible to the other.",
                hint="Remove 'guardian' from INSTALLED_APPS once 'walls' is migrated.",
                id="walls.W002",
            )
        )
    return issues

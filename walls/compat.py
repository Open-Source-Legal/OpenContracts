"""Small helpers kept for import compatibility with ``guardian.compat``."""

from __future__ import annotations

from typing import Any

import django
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group, Permission

__all__ = [
    "Group",
    "Permission",
    "AnonymousUser",
    "check_constraint",
    "get_user_model",
    "user_model_label",
    "get_user_model_path",
    "get_user_permission_full_codename",
    "get_user_permission_codename",
]

# ``get_user_model()`` cannot be called while models are still loading, so
# model definitions reference the user model through this label.
user_model_label: str = getattr(settings, "AUTH_USER_MODEL", "auth.User")


def get_user_model_path() -> str:
    """``app_label.ModelName`` of the active user model."""
    return getattr(settings, "AUTH_USER_MODEL", "auth.User")


def get_user_permission_full_codename(perm: str) -> str:
    """``change`` -> ``auth.change_user`` (or the custom user model's label)."""
    opts = get_user_model()._meta
    return f"{opts.app_label}.{perm}_{opts.model_name}"


def get_user_permission_codename(perm: str) -> str:
    """``change`` -> ``change_user`` (or the custom user model's name)."""
    return get_user_permission_full_codename(perm).split(".")[1]


def check_constraint(condition: Any, name: str) -> Any:
    """``CheckConstraint`` across Django versions.

    The ``check`` argument was renamed to ``condition`` in Django 5.1 and the
    old spelling was removed in 6.0.
    """
    from django.db.models import CheckConstraint

    key = "condition" if django.VERSION >= (5, 1) else "check"
    return CheckConstraint(**{key: condition}, name=name)

"""Django Walls - object permissions with ethical walls.

A drop-in replacement for django-guardian (same models, managers, shortcuts,
backend, admin, mixins and decorators) that adds what legal and other
professional-services software needs on top: ethical walls that override
every grant, and an audit trail of access-control changes.
"""

from __future__ import annotations

from typing import Any

__version__ = "0.1.0"


def get_version() -> str:
    return __version__


def monkey_patch_user() -> None:
    """Add ``get_anonymous``, ``add_obj_perm``, ``del_obj_perm`` and
    ``evict_obj_perms_cache`` to the user model."""
    from django.contrib.auth import get_user_model

    from .mixins import WallsUserMixin

    user_model: Any = get_user_model()
    for name in (
        "get_anonymous",
        "add_obj_perm",
        "del_obj_perm",
        "evict_obj_perms_cache",
    ):
        setattr(user_model, name, WallsUserMixin.__dict__[name])


def monkey_patch_group() -> None:
    """Add ``add_obj_perm`` and ``del_obj_perm`` to the group model."""
    from .mixins import WallsGroupMixin
    from .utils import get_group_model

    group_model: Any = get_group_model()
    for name in ("add_obj_perm", "del_obj_perm"):
        setattr(group_model, name, WallsGroupMixin.__dict__[name])

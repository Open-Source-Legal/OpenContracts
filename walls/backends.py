"""Authentication backend that answers object-level permission checks."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.db import models
from django.db.models import Model
from django.http import HttpRequest

from walls.conf import settings as walls_settings
from walls.core import ObjectPermissionChecker
from walls.ctypes import get_content_type
from walls.exceptions import WrongAppError
from walls.utils import get_anonymous_user


def check_object_support(obj: Any) -> bool:
    """Only Django model instances carry object permissions."""
    return isinstance(obj, models.Model)


def check_user_support(user_obj: Any) -> tuple[bool, Any]:
    """Map an anonymous visitor to the anonymous user row, if enabled."""
    if not user_obj.is_authenticated:
        if walls_settings.ANONYMOUS_USER_NAME is None:
            return False, user_obj
        user_obj = get_anonymous_user()
    return True, user_obj


def check_support(user_obj: Any, obj: Any) -> tuple[bool, Any]:
    if not check_object_support(obj):
        return False, user_obj
    return check_user_support(user_obj)


class ObjectPermissionBackend:
    """Add to ``AUTHENTICATION_BACKENDS`` to make ``user.has_perm(perm, obj)``
    consult object permissions and ethical walls.

    It never authenticates anybody and answers ``False`` when no object is
    given, leaving model-level checks to ``ModelBackend``.
    """

    supports_object_permissions = True
    supports_anonymous_user = True
    supports_inactive_user = True

    def authenticate(
        self,
        request: HttpRequest | None,
        username: str | None = None,
        password: str | None = None,
        **kwargs: Any,
    ) -> Any:
        return None

    def has_perm(self, user_obj: Any, perm: str, obj: Model | None = None) -> bool:
        support, user_obj = check_support(user_obj, obj)
        if not support:
            return False
        assert obj is not None
        if "." in perm:
            app_label, _ = perm.split(".", 1)
            if app_label != obj._meta.app_label:
                ctype = get_content_type(obj)
                if app_label != ctype.app_label:
                    raise WrongAppError(
                        f"Passed perm has app label of '{app_label}' while "
                        f"given obj has app label '{obj._meta.app_label}' and given obj "
                        f"content_type has app label '{ctype.app_label}'"
                    )
        return ObjectPermissionChecker(user_obj).has_perm(perm, obj)

    def get_group_permissions(
        self, user_obj: Any, obj: Model | None = None
    ) -> Iterable[str]:
        support, user_obj = check_support(user_obj, obj)
        if not support:
            return set()
        assert obj is not None
        return set(ObjectPermissionChecker(user_obj).get_group_perms(obj))

    def get_all_permissions(
        self, user_obj: Any, obj: Model | None = None
    ) -> Iterable[str]:
        support, user_obj = check_support(user_obj, obj)
        if not support:
            return set()
        assert obj is not None
        return set(ObjectPermissionChecker(user_obj).get_perms(obj))

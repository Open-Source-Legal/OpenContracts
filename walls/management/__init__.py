"""Creates the anonymous user row after migrations."""

from __future__ import annotations

from typing import Any

from django.contrib.auth import get_user_model
from django.db import DatabaseError, router
from django.utils.module_loading import import_string

from walls.conf import settings as walls_settings


def get_init_anonymous_user(User: Any) -> Any:
    """Build (but do not save) the user that represents anonymous visitors.

    Point ``WALLS_GET_INIT_ANONYMOUS_USER`` at your own function when the
    user model needs more than a username.
    """
    user = User(**{User.USERNAME_FIELD: walls_settings.ANONYMOUS_USER_NAME})
    user.set_unusable_password()
    return user


def create_anonymous_user(sender: Any, **kwargs: Any) -> None:
    """``post_migrate`` receiver: make sure the anonymous user row exists."""
    User = get_user_model()
    using = kwargs["using"]
    if not router.allow_migrate_model(using, User):
        return
    lookup = {User.USERNAME_FIELD: walls_settings.ANONYMOUS_USER_NAME}
    try:
        if User.objects.using(using).filter(**lookup).exists():
            return
        build = import_string(walls_settings.GET_INIT_ANONYMOUS_USER)
        build(User).save(using=using)
    except DatabaseError:
        # The user table does not exist (yet); a later migrate will retry.
        return

"""Class-based-view mixins and model mixins. Names match ``guardian.mixins``."""

from __future__ import annotations

import warnings
from collections.abc import Iterable
from inspect import isawaitable, iscoroutinefunction
from types import GeneratorType
from typing import Any

from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.auth import REDIRECT_FIELD_NAME
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.db.models import Model, QuerySet
from django.http import HttpRequest, HttpResponse

from walls.shortcuts import get_objects_for_user
from walls.utils import (
    get_40x_or_None,
    get_anonymous_user,
    get_group_obj_perms_model,
    get_user_obj_perms_model,
)


def _required_permissions(view: Any, permission_required: Any) -> list[str]:
    if isinstance(permission_required, str):
        return [permission_required]
    if isinstance(permission_required, GeneratorType):
        # A generator is exhausted by the first request and then requires
        # nothing at all - a silent security hole.
        warnings.warn(
            "Using generators for 'permission_required' is deprecated. Use a "
            "list or tuple: a generator can only be consumed once.",
            DeprecationWarning,
            stacklevel=3,
        )
    if isinstance(permission_required, Iterable):
        return [perm for perm in permission_required]
    raise ImproperlyConfigured(
        f"'{type(view).__name__}' requires 'permission_required' attribute to be "
        f"set to '<app_label>.<permission codename>' but is set to "
        f"'{permission_required}' instead"
    )


class LoginRequiredMixin:
    """Redirect anonymous visitors to the login page.

    Works on synchronous and asynchronous class-based views.
    """

    redirect_field_name = REDIRECT_FIELD_NAME
    login_url = settings.LOGIN_URL

    def dispatch(self, request: HttpRequest, *args: Any, **kwargs: Any) -> Any:
        dispatch = super().dispatch  # type: ignore[misc]
        guarded = login_required(
            redirect_field_name=self.redirect_field_name, login_url=self.login_url
        )(dispatch)
        if getattr(self, "view_is_async", False):
            return self._login_adispatch(guarded, request, *args, **kwargs)
        return guarded(request, *args, **kwargs)

    async def _login_adispatch(
        self, guarded: Any, request: HttpRequest, *args: Any, **kwargs: Any
    ) -> Any:
        if iscoroutinefunction(guarded):
            return await guarded(request, *args, **kwargs)
        response = await sync_to_async(guarded)(request, *args, **kwargs)
        if isawaitable(response):
            response = await response
        return response


class PermissionRequiredMixin:
    """Require permissions on the view's object before dispatching.

    Class attributes:
        permission_required: one permission or a list of them.
        login_url / redirect_field_name: where to send visitors who fail.
        return_403 / return_404: answer with that status instead of redirecting.
        raise_exception: raise ``PermissionDenied`` instead of responding.
        accept_global_perms: a model-level permission is enough.
        any_perm: one of the permissions is enough.
        permission_object: object to check; defaults to ``get_object()``.
    """

    login_url: str = settings.LOGIN_URL
    permission_required: str | list[str] | None = None
    redirect_field_name: str = REDIRECT_FIELD_NAME
    return_403: bool = False
    return_404: bool = False
    raise_exception: bool = False
    object_permission_denied_message: str = ""
    accept_global_perms: bool = False
    any_perm: bool = False

    def get_object_permission_denied_message(self) -> str:
        return self.object_permission_denied_message

    def get_required_permissions(self, request: HttpRequest | None = None) -> list[str]:
        return _required_permissions(self, self.permission_required)

    def get_permission_object(self) -> Any:
        if hasattr(self, "permission_object"):
            return self.permission_object
        return (
            hasattr(self, "get_object")
            and self.get_object()
            or getattr(self, "object", None)
        )

    def check_permissions(self, request: HttpRequest) -> HttpResponse | None:
        return self._check_permissions_for_object(request, self.get_permission_object())

    def _check_permissions_for_object(
        self, request: HttpRequest, obj: Any
    ) -> HttpResponse | None:
        forbidden = get_40x_or_None(
            request,
            perms=self.get_required_permissions(request),
            obj=obj,
            login_url=self.login_url,
            redirect_field_name=self.redirect_field_name,
            return_403=self.return_403,
            return_404=self.return_404,
            permission_denied_message=self.get_object_permission_denied_message(),
            accept_global_perms=self.accept_global_perms,
            any_perm=self.any_perm,
        )
        if forbidden:
            self.on_permission_check_fail(request, forbidden, obj=obj)
            if self.raise_exception:
                raise PermissionDenied(self.get_object_permission_denied_message())
        return forbidden

    def on_permission_check_fail(
        self, request: HttpRequest, response: HttpResponse, obj: Any = None
    ) -> None:
        """Hook called when the check fails. Does nothing by default."""

    async def aget_permission_object(self) -> Any:
        if iscoroutinefunction(self.get_permission_object):
            return await self.get_permission_object()
        obj = await sync_to_async(self.get_permission_object)()
        if isawaitable(obj):  # an async get_object() was returned un-awaited
            obj = await obj or getattr(self, "object", None)
        return obj

    async def acheck_permissions(self, request: HttpRequest) -> HttpResponse | None:
        obj = await self.aget_permission_object()
        return await sync_to_async(self._check_permissions_for_object)(request, obj)

    def dispatch(self, request: HttpRequest, *args: Any, **kwargs: Any) -> Any:
        self.request = request
        self.args = args
        self.kwargs = kwargs
        if getattr(self, "view_is_async", False):
            return self.adispatch(request, *args, **kwargs)
        response = self.check_permissions(request)
        if response:
            return response
        return super().dispatch(request, *args, **kwargs)  # type: ignore[misc]

    async def adispatch(self, request: HttpRequest, *args: Any, **kwargs: Any) -> Any:
        response = await self.acheck_permissions(request)
        if response:
            return response
        return await super().dispatch(request, *args, **kwargs)  # type: ignore[misc]


class PermissionListMixin:
    """Limit a list view's queryset to objects the user holds permissions on.

    Class attributes:
        permission_required: one permission or a list of them.
        get_objects_for_user_extra_kwargs: extra arguments for
            :func:`walls.shortcuts.get_objects_for_user`.
    """

    permission_required: str | list[str] | None = None
    get_objects_for_user_extra_kwargs: dict = {}

    def get_required_permissions(self, request: HttpRequest | None = None) -> list[str]:
        return _required_permissions(self, self.permission_required)

    def get_user_object_kwargs(self, queryset: QuerySet) -> dict:
        """Arguments passed to :func:`walls.shortcuts.get_objects_for_user`."""
        return dict(
            user=self.request.user,  # type: ignore[attr-defined]
            perms=self.get_required_permissions(self.request),  # type: ignore[attr-defined]
            klass=queryset,
            **self.get_objects_for_user_extra_kwargs,
        )

    def get_get_objects_for_user_kwargs(self, queryset: QuerySet) -> dict:
        warnings.warn(
            "get_get_objects_for_user_kwargs is deprecated. Use "
            "get_user_object_kwargs, which behaves identically.",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.get_user_object_kwargs(queryset)

    def get_queryset(self, *args: Any, **kwargs: Any) -> QuerySet:
        queryset = super().get_queryset(*args, **kwargs)  # type: ignore[misc]
        return get_objects_for_user(**self.get_user_object_kwargs(queryset))


class WallsUserMixin:
    """Add to a custom user model instead of relying on monkey patching."""

    @staticmethod
    def get_anonymous() -> Any:
        return get_anonymous_user()

    def add_obj_perm(self, perm: str, obj: Model) -> Any:
        return get_user_obj_perms_model(obj).objects.assign_perm(perm, self, obj)

    def del_obj_perm(self, perm: str, obj: Model) -> Any:
        return get_user_obj_perms_model(obj).objects.remove_perm(perm, self, obj)

    def evict_obj_perms_cache(self) -> bool:
        from walls.utils import evict_obj_perms_cache

        return evict_obj_perms_cache(self)


class WalledSuperuserMixin:
    """Make ``user.has_perm(perm, obj)`` honour walls for superusers.

    Django answers ``True`` for an active superuser before any backend is
    asked, so a wall cannot reach that call on its own. Put this mixin
    *before* ``PermissionsMixin`` / ``AbstractUser`` in a custom user model
    to close the gap. ``ObjectPermissionChecker``, the shortcuts and
    ``walls.barriers`` apply walls to superusers regardless.
    """

    def has_perm(self, perm: str, obj: Any = None) -> bool:
        from walls import barriers

        if (
            obj is not None
            and getattr(self, "is_active", False)
            and getattr(self, "is_superuser", False)
            and isinstance(obj, Model)
            and barriers.is_walled(self, obj, perm)
        ):
            return False
        return super().has_perm(perm, obj)  # type: ignore[misc]


class WallsGroupMixin:
    """Add to a custom group model instead of relying on monkey patching."""

    def add_obj_perm(self, perm: str, obj: Model) -> Any:
        return get_group_obj_perms_model(obj).objects.assign_perm(perm, self, obj)

    def del_obj_perm(self, perm: str, obj: Model) -> Any:
        return get_group_obj_perms_model(obj).objects.remove_perm(perm, self, obj)


#: django-guardian compatible aliases.
GuardianUserMixin = WallsUserMixin
GuardianGroupMixin = WallsGroupMixin

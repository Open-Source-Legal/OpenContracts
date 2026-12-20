"""View decorators. Names and arguments match ``guardian.decorators``."""

from __future__ import annotations

from functools import wraps
from inspect import iscoroutinefunction
from typing import Any

from asgiref.sync import sync_to_async
from django.apps import apps
from django.conf import settings
from django.contrib.auth import REDIRECT_FIELD_NAME
from django.db.models import Model
from django.db.models.base import ModelBase
from django.db.models.query import QuerySet
from django.shortcuts import get_object_or_404

from walls.exceptions import WallsError
from walls.utils import get_40x_or_None


def _resolve_object(lookup_variables: Any, kwargs: dict[str, Any]) -> Any:
    model, lookups = lookup_variables[0], lookup_variables[1:]
    if isinstance(model, str):
        parts = model.split(".")
        if len(parts) != 2:
            raise WallsError(
                "If model should be looked up from string it needs format: "
                "'app_label.ModelClass'"
            )
        model = apps.get_model(parts[0], parts[1])
    elif not isinstance(model, (ModelBase, QuerySet)) and not (
        isinstance(model, type) and issubclass(model, Model)
    ):
        raise WallsError(
            "First lookup argument must always be a model, string pointing at "
            f"app label and model name or queryset. Its value is: {model}"
        )
    if len(lookups) % 2 != 0:
        raise WallsError(
            "Lookup variables must be provided as pairs of lookup_string and "
            "view_arg"
        )
    lookup = {}
    for field, view_arg in zip(lookups[::2], lookups[1::2]):
        if view_arg not in kwargs:
            raise WallsError(f"Argument {view_arg} was not passed into view function")
        lookup[field] = kwargs[view_arg]
    return get_object_or_404(model, **lookup)


def permission_required(perm: str, lookup_variables: Any = None, **kwargs: Any) -> Any:
    """Require ``perm`` on an object looked up from the view arguments.

    ``lookup_variables`` is ``(model, lookup, view_arg, ...)``, e.g.
    ``(Matter, "slug", "matter_slug")``. Without it the permission is checked
    without an object.

    Keyword arguments: ``login_url``, ``redirect_field_name``, ``return_403``,
    ``return_404``, ``accept_global_perms``, ``any_perm``. Works on
    synchronous and asynchronous views.
    """
    login_url = kwargs.pop("login_url", settings.LOGIN_URL)
    redirect_field_name = kwargs.pop("redirect_field_name", REDIRECT_FIELD_NAME)
    return_403 = kwargs.pop("return_403", False)
    return_404 = kwargs.pop("return_404", False)
    accept_global_perms = kwargs.pop("accept_global_perms", False)
    any_perm = kwargs.pop("any_perm", False)

    if not isinstance(perm, str):
        raise WallsError(
            f"First argument must be in format: 'app_label.codename or a callable' (is {perm!r})"
        )

    def denial(request: Any, view_kwargs: dict[str, Any]) -> Any:
        obj = (
            _resolve_object(lookup_variables, view_kwargs) if lookup_variables else None
        )
        return get_40x_or_None(
            request,
            perms=[perm],
            obj=obj,
            login_url=login_url,
            redirect_field_name=redirect_field_name,
            return_403=return_403,
            return_404=return_404,
            accept_global_perms=accept_global_perms,
            any_perm=any_perm,
        )

    def decorator(view_func: Any) -> Any:
        if iscoroutinefunction(view_func):

            @wraps(view_func)
            async def _awrapped(request: Any, *args: Any, **view_kwargs: Any) -> Any:
                response = await sync_to_async(denial)(request, view_kwargs)
                if response:
                    return response
                return await view_func(request, *args, **view_kwargs)

            return _awrapped

        @wraps(view_func)
        def _wrapped(request: Any, *args: Any, **view_kwargs: Any) -> Any:
            response = denial(request, view_kwargs)
            if response:
                return response
            return view_func(request, *args, **view_kwargs)

        return _wrapped

    return decorator


def permission_required_or_403(perm: str, *args: Any, **kwargs: Any) -> Any:
    """Like :func:`permission_required` but answers 403 instead of redirecting."""
    kwargs["return_403"] = True
    return permission_required(perm, *args, **kwargs)


def permission_required_or_404(perm: str, *args: Any, **kwargs: Any) -> Any:
    """Like :func:`permission_required` but answers 404 instead of redirecting."""
    kwargs["return_404"] = True
    return permission_required(perm, *args, **kwargs)

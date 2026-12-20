"""Internal helpers. The public names match ``guardian.utils``."""

from __future__ import annotations

import logging
import os
import time
from collections import defaultdict
from typing import Any

from django.apps import apps as django_apps
from django.conf import settings
from django.contrib.auth import REDIRECT_FIELD_NAME, get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.db.models import Model, QuerySet
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseForbidden,
    HttpResponseNotFound,
)
from django.shortcuts import render

from walls import registry
from walls.conf import settings as walls_settings
from walls.ctypes import get_content_type
from walls.exceptions import NotUserNorGroup

logger = logging.getLogger(__name__)

_ORPHAN_SCAN_BATCH = 1000


def abspath(*args: str) -> str:
    """Join path arguments and return their absolute path."""
    return os.path.abspath(os.path.join(*args))


# --------------------------------------------------------------------------
# Anonymous user
# --------------------------------------------------------------------------
def _get_anonymous_user_uncached() -> Any:
    user_model = get_user_model()
    lookup = {user_model.USERNAME_FIELD: walls_settings.ANONYMOUS_USER_NAME}
    return user_model.objects.get(**lookup)


def _get_anonymous_user_cached() -> Any:
    key = f"walls:anonymous_user:{walls_settings.ANONYMOUS_USER_NAME}"
    user = cache.get(key)
    if user is None:
        user = _get_anonymous_user_uncached()
        ttl = walls_settings.ANONYMOUS_USER_CACHE_TTL
        cache.set(key, user, None if ttl == -1 else ttl)
    return user


def get_anonymous_user() -> Any:
    """The database row that stands in for unauthenticated visitors.

    Object permissions granted to this user apply to every anonymous
    request. ``WALLS_ANONYMOUS_USER_CACHE_TTL`` controls caching: ``0`` (the
    default) hits the database on every call, a positive number caches for
    that many seconds and ``-1`` caches without expiry.
    """
    ttl = walls_settings.ANONYMOUS_USER_CACHE_TTL
    if ttl > 0 or ttl == -1:
        return _get_anonymous_user_cached()
    return _get_anonymous_user_uncached()


# --------------------------------------------------------------------------
# Identity
# --------------------------------------------------------------------------
def get_group_model() -> Any:
    """The group model object permissions are attached to."""
    return get_group_obj_perms_model().group.field.related_model


def get_identity(identity: Any) -> tuple[Any | None, Any | None]:
    """Split ``identity`` into ``(user, group)``; exactly one side is set.

    Accepts a user, an ``AnonymousUser`` (mapped to the anonymous user row),
    a group, or a queryset / list of users or groups for bulk calls.
    """
    if isinstance(identity, AnonymousUser):
        identity = get_anonymous_user()

    user_model = get_user_model()
    group_model = get_group_model()

    if isinstance(identity, QuerySet):
        if issubclass(identity.model, user_model):
            return identity, None
        if issubclass(identity.model, group_model):
            return None, identity
    if isinstance(identity, list):
        if not identity:
            return None, None
        if isinstance(identity[0], user_model):
            return identity, None
        if isinstance(identity[0], group_model):
            return None, identity
    if isinstance(identity, user_model):
        return identity, None
    if isinstance(identity, group_model):
        return None, identity

    raise NotUserNorGroup(
        "User/AnonymousUser or Group instance is required (got %s)" % identity
    )


def group_member_ids(group_ids: Any) -> QuerySet:
    """User ids that belong to any of ``group_ids`` (membership table only)."""
    field: Any = get_user_model()._meta.get_field("groups")
    through = field.remote_field.through
    return through.objects.filter(
        **{f"{field.m2m_reverse_field_name()}_id__in": group_ids}
    ).values(f"{field.m2m_field_name()}_id")


def group_memberships(user_ids: Any) -> dict[Any, set[Any]]:
    """``user id -> group ids`` for the given users, in one query."""
    field: Any = get_user_model()._meta.get_field("groups")
    through = field.remote_field.through
    user_column = f"{field.m2m_field_name()}_id"
    group_column = f"{field.m2m_reverse_field_name()}_id"
    memberships: dict[Any, set[Any]] = defaultdict(set)
    for user_id, group_id in through.objects.filter(
        **{f"{user_column}__in": list(user_ids)}
    ).values_list(user_column, group_column):
        memberships[user_id].add(group_id)
    return memberships


# --------------------------------------------------------------------------
# View helper
# --------------------------------------------------------------------------
def get_40x_or_None(
    request: HttpRequest,
    perms: list[str],
    obj: Any | None = None,
    login_url: Any | None = None,
    redirect_field_name: str | None = None,
    return_403: bool = False,
    return_404: bool = False,
    permission_denied_message: str = "",
    accept_global_perms: bool = False,
    any_perm: bool = False,
) -> HttpResponse | None:
    """``None`` when the request user holds ``perms``; a denial response otherwise."""
    login_url = login_url or settings.LOGIN_URL
    redirect_field_name = redirect_field_name or REDIRECT_FIELD_NAME
    combine = any if any_perm else all
    user: Any = request.user

    granted = False
    if accept_global_perms:
        granted = combine(user.has_perm(perm) for perm in perms)
    if not granted:
        granted = combine(user.has_perm(perm, obj) for perm in perms)
    if granted:
        return None

    if return_403:
        if walls_settings.RENDER_403:
            response = render(
                request,
                walls_settings.TEMPLATE_403,
                context={"exception": permission_denied_message},
            )
            response.status_code = 403
            return response
        if walls_settings.RAISE_403:
            raise PermissionDenied(permission_denied_message)
        return HttpResponseForbidden()
    if return_404:
        if walls_settings.RENDER_404:
            response = render(request, walls_settings.TEMPLATE_404)
            response.status_code = 404
            return response
        if walls_settings.RAISE_404:
            raise Http404
        return HttpResponseNotFound()

    from django.contrib.auth.views import redirect_to_login

    return redirect_to_login(request.get_full_path(), login_url, redirect_field_name)


# --------------------------------------------------------------------------
# Object-permission model resolution
# --------------------------------------------------------------------------
def get_obj_perm_model_by_conf(setting_name: str) -> type[Model]:
    """The generic object-permission model named by a Walls setting."""
    setting_value: str = getattr(walls_settings, setting_name)
    try:
        return django_apps.get_model(setting_value, require_ready=False)
    except ValueError as e:
        raise ImproperlyConfigured(
            f"{setting_value} must be of the form 'app_label.model_name'"
        ) from e
    except LookupError as e:
        raise ImproperlyConfigured(
            f"{setting_name} refers to model '{setting_value}' that has not been installed"
        ) from e


def _direct_candidates(model: type[Model], base_cls: type[Model]) -> list[Any]:
    """Direct permission models whose ``content_object`` targets ``model``."""
    target_ctype = get_content_type(model)
    found: list[Any] = []
    for relation in model._meta.get_fields():
        if not (
            relation.auto_created and (relation.one_to_many or relation.one_to_one)
        ):
            continue
        candidate: Any = getattr(relation, "related_model", None)
        if candidate is None or not issubclass(candidate, base_cls):
            continue
        if candidate.objects.is_generic():
            continue
        fk: Any = candidate._meta.get_field("content_object")
        if get_content_type(fk.remote_field.model) == target_ctype:
            found.append(candidate)
    return found


def get_obj_perms_model(
    obj: Model | type[Model] | None, base_cls: type[Model], generic_cls: type[Model]
) -> type[Model]:
    """The object-permission model that stores grants for ``obj``'s class.

    A *direct* model (one with a real ``content_object`` foreign key to the
    target) wins over ``generic_cls``. A direct model can be switched off
    with a class attribute ``enabled = False``.
    """
    if obj is None:
        return generic_cls
    model = obj.__class__ if isinstance(obj, Model) else obj
    key = (model, base_cls, walls_settings.GET_CONTENT_TYPE)
    candidates = registry.cached_models(
        registry._perms_models, key, lambda: _direct_candidates(model, base_cls)
    )
    for candidate in candidates:
        if candidate is not generic_cls and getattr(candidate, "enabled", True):
            return candidate
    return generic_cls


def get_direct_obj_perms_models(
    base_cls: type[Model], generic_cls: type[Model]
) -> list[type[Model]]:
    """Every installed, enabled direct object-permission model."""

    def build() -> list[type[Model]]:
        return [
            model
            for model in django_apps.get_models()
            if issubclass(model, base_cls)
            and model is not generic_cls
            and not model._meta.abstract
            and not model._meta.proxy
            and not model.objects.is_generic()  # type: ignore[attr-defined]
            # Only the model that declares ``content_object`` owns the rows;
            # multi-table children would read the same rows twice.
            and any(f.name == "content_object" for f in model._meta.local_fields)
        ]

    models = registry.cached_models(
        registry._direct_models, (base_cls, generic_cls), build
    )
    return [model for model in models if getattr(model, "enabled", True)]


def get_user_obj_perms_model(obj: Model | type[Model] | None = None) -> Any:
    """Model that links ``obj``'s class to users (generic when ``obj`` is None)."""
    from walls.models import UserObjectPermissionBase

    generic = get_obj_perm_model_by_conf("USER_OBJ_PERMS_MODEL")
    return get_obj_perms_model(obj, UserObjectPermissionBase, generic)


def get_group_obj_perms_model(obj: Model | type[Model] | None = None) -> Any:
    """Model that links ``obj``'s class to groups (generic when ``obj`` is None)."""
    from walls.models import GroupObjectPermissionBase

    generic = get_obj_perm_model_by_conf("GROUP_OBJ_PERMS_MODEL")
    return get_obj_perms_model(obj, GroupObjectPermissionBase, generic)


# --------------------------------------------------------------------------
# Checker prefetch cache
# --------------------------------------------------------------------------
PERMS_CACHE_ATTR = "_walls_perms_cache"


def evict_obj_perms_cache(obj: Any) -> bool:
    """Drop the auto-prefetch cache stored on a user or group instance."""
    if hasattr(obj, PERMS_CACHE_ATTR):
        delattr(obj, PERMS_CACHE_ATTR)
        return True
    return False


# --------------------------------------------------------------------------
# Orphans
# --------------------------------------------------------------------------
def _orphan_pks(rows: list[tuple[Any, int, str]]) -> list[Any]:
    """Primary keys of generic rows whose target object no longer exists.

    ``rows`` holds ``(row pk, content_type_id, object_pk)``. One existence
    query is issued per content type in the batch instead of one per row.
    """
    from django.contrib.contenttypes.models import ContentType

    by_ctype: dict[int, list[tuple[Any, str]]] = defaultdict(list)
    for row_pk, ctype_id, object_pk in rows:
        by_ctype[ctype_id].append((row_pk, object_pk))

    orphans: list[Any] = []
    for ctype_id, entries in by_ctype.items():
        model = ContentType.objects.get_for_id(ctype_id).model_class()
        if model is None:  # the model itself is gone
            orphans.extend(row_pk for row_pk, _ in entries)
            continue
        pk_field = model._meta.pk
        wanted: dict[str, Any] = {}
        for _, object_pk in entries:
            try:
                wanted[object_pk] = pk_field.to_python(object_pk)
            except Exception:  # an unparsable key can never match a row
                continue
        existing = {
            str(pk)
            for pk in model._base_manager.filter(
                pk__in=list(wanted.values())
            ).values_list("pk", flat=True)
        }
        orphans.extend(
            row_pk
            for row_pk, object_pk in entries
            if object_pk not in wanted or str(wanted[object_pk]) not in existing
        )
    return orphans


def _clean_orphans_in(
    perm_model: Any, batch_size: int, skip_rows: int, budget: dict[str, Any]
) -> tuple[int, int, bool]:
    """Scan one table. Returns ``(deleted, scanned, reached_the_end)``."""
    deleted = scanned = 0
    last_pk = None
    queryset = perm_model.objects.order_by("pk")
    while True:
        if budget["batches"] is not None and budget["batches"] <= 0:
            return deleted, scanned, False
        if budget["deadline"] is not None and time.monotonic() >= budget["deadline"]:
            logger.info("Time limit reached; stopping orphan cleanup.")
            budget["batches"] = 0
            return deleted, scanned, False
        # Only the first batch uses an offset: deleting orphans shifts the
        # remaining rows, so later batches continue after the last key seen.
        if last_pk is None:
            page = queryset[skip_rows : skip_rows + batch_size]
        else:
            page = queryset.filter(pk__gt=last_pk)[:batch_size]
        rows = list(page.values_list("pk", "content_type_id", "object_pk"))
        if not rows:
            return deleted, scanned, True
        last_pk = rows[-1][0]
        scanned += len(rows)
        orphan_pks = _orphan_pks(rows)
        if orphan_pks:
            perm_model.objects.filter(pk__in=orphan_pks).delete()
            deleted += len(orphan_pks)
        budget["processed"] += 1
        if budget["batches"] is not None:
            budget["batches"] -= 1


def clean_orphan_obj_perms(
    batch_size: int | None = None,
    max_batches: int | None = None,
    max_duration_secs: int | None = None,
    skip_batches: int = 0,
) -> int:
    """Delete generic object permissions whose target object is gone.

    Rows in *direct* permission tables are removed by their foreign key and
    never become orphans; only the generic tables need this. Existence is
    checked with one query per content type and batch, not one per row.

    Parameters:
        batch_size: rows scanned per batch (default 1000).
        max_batches: stop after this many batches.
        max_duration_secs: stop once this much time has passed.
        skip_batches: batches to skip first, counted over the user table and
            then the group table. A run that stops early logs the value to
            pass here to resume.

    Returns:
        The number of rows removed.
    """
    size = batch_size or _ORPHAN_SCAN_BATCH
    budget: dict[str, Any] = {
        "batches": max_batches,
        "deadline": (
            None if max_duration_secs is None else time.monotonic() + max_duration_secs
        ),
        "processed": 0,
    }
    user_model = get_user_obj_perms_model()
    group_model = get_group_obj_perms_model()

    skip_rows = skip_batches * size
    user_total = user_model.objects.count()
    user_skip = min(skip_rows, user_total)
    group_skip = max(0, skip_rows - user_total)

    deleted, scanned, user_done = _clean_orphans_in(user_model, size, user_skip, budget)
    kept = user_skip + scanned - deleted  # rows that still precede the cursor
    if user_done:
        group_deleted, group_scanned, _ = _clean_orphans_in(
            group_model, size, group_skip, budget
        )
        kept = (user_total - deleted) + group_skip + group_scanned - group_deleted
        deleted += group_deleted

    logger.info(
        "Orphan object permission cleanup finished. Removed: %d | Batches: %d",
        deleted,
        budget["processed"],
    )
    if batch_size:
        # Rounding down may rescan a few rows on resume but never skips any.
        hint = f"clean_orphan_obj_perms(batch_size={size}, skip_batches={kept // size}"
        if max_batches is not None:
            hint += f", max_batches={max_batches}"
        if max_duration_secs is not None:
            hint += f", max_duration_secs={max_duration_secs}"
        logger.info("To resume cleanup, call: %s)", hint)
    return deleted

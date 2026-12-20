"""``ObjectPermissionChecker`` - the read side of object permissions."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.contrib.auth.models import Permission
from django.db.models import Model, Q, QuerySet
from django.utils.encoding import force_str

from walls import barriers
from walls.conf import settings as walls_settings
from walls.ctypes import get_content_type
from walls.utils import (
    PERMS_CACHE_ATTR,
    get_group_obj_perms_model,
    get_identity,
    get_user_obj_perms_model,
)


def _get_pks_model_and_ctype(objects: Any) -> tuple[list[str], Any, Any]:
    """Keys, model and content type of a homogeneous iterable of objects."""
    model: Any = None
    if isinstance(objects, QuerySet):
        model = objects.model
        pks = [force_str(pk) for pk in objects.values_list("pk", flat=True)]
        return pks, model, get_content_type(model)
    pks = []
    for obj in objects:
        if model is None:
            model = type(obj)
        pks.append(force_str(obj.pk))
    return pks, model, get_content_type(model) if model is not None else None


class ObjectPermissionChecker:
    """Answers "what may this user or group do with this object?".

    Results are remembered per object for the life of the checker, so reuse
    one instance within a request. A checker never notices grants made after
    it first looked at an object.

    For users the answer includes ethical walls: a permission that a wall
    takes away is not reported, however it was granted. ``get_user_perms``
    and ``get_group_perms`` report the stored grants as they are.
    """

    def __init__(self, user_or_group: Any = None) -> None:
        self.user, self.group = get_identity(user_or_group)
        self._obj_perms_cache: dict[tuple[Any, str], list[str]] = {}
        self._all_codenames: dict[Any, list[str]] = {}

    # --------------------------------------------------------------- checks
    def has_perm(self, perm: str, obj: Model) -> bool:
        """``perm`` may carry an app label; it is ignored when present."""
        if self.user and not self.user.is_active:
            return False
        if "." in perm:
            _, perm = perm.split(".", 1)
        held = self.get_perms(obj)
        if self.user and self.user.is_superuser:
            # A superuser holds everything, including codenames that are not
            # permissions of the model, unless a wall is in the way.
            if perm in held or not barriers.enforced_for(self.user):
                return True
            everything = self._model_codenames(get_content_type(obj))
            return perm not in everything and (bool(held) or not everything)
        return perm in held

    def get_perms(self, obj: Model) -> list[str]:
        """Codenames the user or group effectively holds on ``obj``."""
        if self.user and not self.user.is_active:
            return []
        ctype = get_content_type(obj)
        key = (ctype.id, force_str(obj.pk))
        cached = self._obj_perms_cache.get(key)
        if cached is not None:
            return cached

        if self.user and self.user.is_superuser:
            perms = list(self._model_codenames(ctype))
        elif walls_settings.AUTO_PREFETCH:
            perms = list(self._auto_prefetched(type(obj), ctype).get(key, ()))
        else:
            perms = list(self._granted_codenames(obj, ctype))
        perms = self._without_walled(obj, perms)
        self._obj_perms_cache[key] = perms
        return perms

    def get_local_cache_key(self, obj: Model) -> tuple[Any, str]:
        return get_content_type(obj).id, force_str(obj.pk)

    def _model_codenames(self, ctype: Any) -> list[str]:
        """Every permission codename of a model, fetched once per checker."""
        codenames = self._all_codenames.get(ctype.id)
        if codenames is None:
            codenames = self._all_codenames[ctype.id] = list(
                Permission.objects.filter(content_type=ctype).values_list(
                    "codename", flat=True
                )
            )
        return codenames

    # ---------------------------------------------------------- raw grants
    def _row_filter(self, model: Any, ctype: Any, obj: Model) -> dict[str, Any]:
        if model.objects.is_generic():
            return {"content_type": ctype, "object_pk": force_str(obj.pk)}
        return {"content_object_id": obj.pk}

    def _user_rows(self, obj: Model, ctype: Any) -> QuerySet:
        model = get_user_obj_perms_model(obj)
        return model.objects.filter(
            user=self.user, **self._row_filter(model, ctype, obj)
        )

    def _group_rows(self, obj: Model, ctype: Any) -> QuerySet:
        model = get_group_obj_perms_model(obj)
        rows = model.objects.filter(**self._row_filter(model, ctype, obj))
        if self.user:
            return rows.filter(group__in=self.user.groups.all())
        return rows.filter(group=self.group)

    def _codenames(self, ctype: Any, *row_sets: QuerySet) -> QuerySet:
        granted = Q()
        for rows in row_sets:
            granted |= Q(pk__in=rows.values("permission_id"))
        return Permission.objects.filter(granted, content_type=ctype).values_list(
            "codename", flat=True
        )

    def _granted_codenames(self, obj: Model, ctype: Any) -> QuerySet:
        """User and group grants on ``obj`` in one query."""
        if self.user:
            return self._codenames(
                ctype, self._user_rows(obj, ctype), self._group_rows(obj, ctype)
            )
        return self._codenames(ctype, self._group_rows(obj, ctype))

    def get_user_perms(self, obj: Model) -> QuerySet:
        """Codenames granted to the user directly (groups not included)."""
        if not self.user or not self.user.is_active:
            return Permission.objects.none().values_list("codename", flat=True)
        ctype = get_content_type(obj)
        return self._codenames(ctype, self._user_rows(obj, ctype))

    def get_group_perms(self, obj: Model) -> QuerySet:
        """Codenames granted through the user's groups, or to the group."""
        if self.user and not self.user.is_active:
            return Permission.objects.none().values_list("codename", flat=True)
        ctype = get_content_type(obj)
        return self._codenames(ctype, self._group_rows(obj, ctype))

    # ---------------------------------------------------------------- walls
    def _without_walled(self, obj: Model, perms: list[str]) -> list[str]:
        if not perms or self.user is None:
            return perms
        walled = barriers.blocked_codenames(self.user, obj, perms)
        return [perm for perm in perms if perm not in walled] if walled else perms

    # ------------------------------------------------------------- prefetch
    def prefetch_perms(self, objects: Any) -> bool | list:
        """Load the grants on ``objects`` (one model) in at most two queries.

        Walls are not resolved here; ``get_perms`` applies them per object.
        """
        if self.user and not self.user.is_active:
            return []
        pks, model, ctype = _get_pks_model_and_ctype(objects)
        if model is None:
            return True

        store: dict[tuple[Any, str], list[str]] = {}
        if self.user and self.user.is_superuser:
            everything = self._model_codenames(ctype)
            for pk in pks:
                store[(ctype.id, pk)] = list(everything)
        else:
            for pk in pks:
                store[(ctype.id, pk)] = []
            for source in self._prefetch_sources(model, ctype, pks):
                for object_pk, codename in source:
                    perms = store[(ctype.id, force_str(object_pk))]
                    if codename not in perms:
                        perms.append(codename)

        walled = self._walled_by_object(model, store) if self.user else {}
        for key, perms in store.items():
            blocked = walled.get(key[1])
            self._obj_perms_cache[key] = (
                [perm for perm in perms if perm not in blocked] if blocked else perms
            )
        return True

    def _prefetch_sources(
        self, model: Any, ctype: Any, pks: list[str]
    ) -> Iterable[QuerySet]:
        def rows(perm_model: Any, **who: Any) -> QuerySet:
            if perm_model.objects.is_generic():
                scoped = perm_model.objects.filter(
                    content_type=ctype, object_pk__in=pks, **who
                )
                return scoped.values_list("object_pk", "permission__codename")
            scoped = perm_model.objects.filter(content_object_id__in=pks, **who)
            return scoped.values_list("content_object_id", "permission__codename")

        group_model = get_group_obj_perms_model(model)
        if self.user:
            yield rows(get_user_obj_perms_model(model), user=self.user)
            yield rows(group_model, group__in=self.user.groups.all())
        else:
            yield rows(group_model, group=self.group)

    def _walled_by_object(
        self, model: Any, store: dict[tuple[Any, str], list[str]]
    ) -> dict[str, set[str]]:
        """``object pk -> codenames`` taken away by walls. One query."""
        if not barriers.enforced_for(self.user):
            return {}
        held = sorted({perm for perms in store.values() for perm in perms})
        pks = [key[1] for key, perms in store.items() if perms]
        if not held or not pks:
            return {}
        walled: dict[str, set[str]] = {}
        for pk, *flags in barriers.walled_flags(self.user, model, pks, held):
            blocked = {codename for codename, flag in zip(held, flags) if flag}
            if blocked:
                walled[force_str(pk)] = blocked
        return walled

    # -------------------------------------------------------- auto prefetch
    def _auto_prefetched(
        self, model: Any, ctype: Any
    ) -> dict[tuple[Any, str], list[str]]:
        """Every grant the identity holds on ``model``, loaded once.

        django-guardian loads the grants on *all* models at this point; Walls
        loads only the model being asked about. The store lives on the user
        or group instance, so later checkers for the same instance reuse it
        (drop it with ``walls.utils.evict_obj_perms_cache``).
        """
        identity = self.user if self.user else self.group
        shared = getattr(identity, PERMS_CACHE_ATTR, None)
        if shared is None:
            shared = {"loaded": set(), "perms": {}}
            setattr(identity, PERMS_CACHE_ATTR, shared)
        if ctype.id not in shared["loaded"]:
            for source in self._auto_prefetch_sources(model, ctype):
                for object_pk, codename in source:
                    perms = shared["perms"].setdefault(
                        (ctype.id, force_str(object_pk)), []
                    )
                    if codename not in perms:
                        perms.append(codename)
            shared["loaded"].add(ctype.id)
        return shared["perms"]

    def _auto_prefetch_sources(self, model: Any, ctype: Any) -> Iterable[QuerySet]:
        def rows(perm_model: Any, **who: Any) -> QuerySet:
            if perm_model.objects.is_generic():
                scoped = perm_model.objects.filter(content_type=ctype, **who)
                return scoped.values_list("object_pk", "permission__codename")
            return perm_model.objects.filter(**who).values_list(
                "content_object_id", "permission__codename"
            )

        group_model = get_group_obj_perms_model(model)
        if self.user:
            yield rows(get_user_obj_perms_model(model), user=self.user)
            yield rows(group_model, group__in=self.user.groups.all())
        else:
            yield rows(group_model, group=self.group)

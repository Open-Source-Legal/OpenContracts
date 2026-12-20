"""Write paths for object permissions.

Compatible with ``guardian.managers`` and noticeably cheaper:

* the ``Permission`` row is resolved from a process cache instead of with a
  query per call;
* a single grant is one ``INSERT ... ON CONFLICT`` statement where the
  database supports it, instead of ``SELECT`` + savepoint + ``INSERT``;
* ``assign_perms`` / ``remove_perms`` / ``set_perms`` handle several
  permissions for one principal and object in one statement each.
"""

from __future__ import annotations

import warnings
from collections.abc import Iterable
from typing import Any, TypeAlias

from django.contrib.auth.models import Permission
from django.core.exceptions import FieldDoesNotExist
from django.db import connections, models
from django.db.models import Model, QuerySet
from django.db.models.signals import post_save, pre_save

from walls import registry
from walls.ctypes import get_content_type, is_using_default_content_type
from walls.exceptions import ObjectNotPersisted

_PermType: TypeAlias = Permission | str


def _codename(perm: _PermType) -> str:
    if isinstance(perm, Permission):
        return perm.codename
    return perm.split(".", 1)[1] if "." in perm else perm


def _require_persisted(obj: Model) -> None:
    if getattr(obj, "pk", None) is None:
        raise ObjectNotPersisted("Object %s needs to be persisted first" % obj)


def _instances(queryset: QuerySet | list) -> list[Model]:
    return queryset if isinstance(queryset, list) else list(queryset)


class BaseObjectPermissionManager(models.Manager):
    # ------------------------------------------------------------------ shape
    @property
    def user_or_group_field(self) -> str:
        try:
            self.model._meta.get_field("user")
            return "user"
        except FieldDoesNotExist:
            return "group"

    def is_generic(self) -> bool:
        try:
            self.model._meta.get_field("object_pk")
            return True
        except FieldDoesNotExist:
            return False

    def _object_field(self) -> str:
        return "object_pk" if self.is_generic() else "content_object"

    def _object_kwargs(self, ctype: Any, obj: Model) -> dict[str, Any]:
        """Constructor kwargs that point a row at ``obj``."""
        if not self.is_generic():
            return {"content_object": obj}
        if is_using_default_content_type():
            # Also primes the generic foreign key cache on the new row.
            return {"content_object": obj}
        return {"content_type": ctype, "object_pk": str(obj.pk)}

    def _object_filter(self, obj: Model) -> dict[str, Any]:
        if self.is_generic():
            return {"object_pk": str(obj.pk)}
        return {"content_object_id": obj.pk}

    def _objects_filter(self, pks: Iterable[Any]) -> dict[str, Any]:
        if self.is_generic():
            return {"object_pk__in": [str(pk) for pk in pks]}
        return {"content_object_id__in": list(pks)}

    def _object_key(self) -> str:
        return "object_pk" if self.is_generic() else "content_object_id"

    # ------------------------------------------------------------ permission
    def _permission(self, perm: _PermType, ctype: Any) -> Permission:
        """Resolve to a ``Permission`` valid for ``ctype``.

        Raises ``Permission.DoesNotExist`` for an unknown codename and
        ``ValidationError`` for a permission of another content type.
        """
        from walls.models.permissions import validate_permission_target

        if isinstance(perm, Permission):
            validate_permission_target(perm, ctype)
            return perm
        permission = Permission.objects.get(content_type=ctype, codename=perm)
        registry.remember_permission(permission)
        return permission

    def _permission_id(self, perm: _PermType, ctype: Any) -> int:
        from walls.models.permissions import validate_permission_target

        if isinstance(perm, Permission):
            validate_permission_target(perm, ctype)
            return perm.pk
        pk = registry.permission_id(ctype, perm)
        if pk is None:
            raise Permission.DoesNotExist("Permission matching query does not exist.")
        return pk

    # ----------------------------------------------------------------- upsert
    def _can_upsert(self) -> bool:
        """True when one ``INSERT ... ON CONFLICT ... RETURNING`` can stand in
        for ``get_or_create`` without changing observable behaviour."""
        from walls.models.permissions import BaseObjectPermission

        model = self.model
        if model.save is not BaseObjectPermission.save:
            return False  # a custom save() must keep running
        if pre_save.has_listeners(model) or post_save.has_listeners(model):
            return False  # so must signal receivers
        features = connections[self.db].features
        if not (
            features.can_return_rows_from_bulk_insert
            and features.supports_update_conflicts_with_target
        ):
            return False
        unique = (self.user_or_group_field, "permission", self._object_field())
        return any(set(group) == set(unique) for group in model._meta.unique_together)

    def _upsert(self, rows: list[Any]) -> list[Any]:
        principal = self.user_or_group_field
        return self.bulk_create(
            rows,
            update_conflicts=True,
            unique_fields=[principal, "permission", self._object_field()],
            update_fields=[principal],
        )

    # ----------------------------------------------------------------- assign
    def assign_perm(self, perm: _PermType, user_or_group: Any, obj: Model) -> Any:
        """Grant ``perm`` on ``obj``. Returns the (new or existing) row."""
        from walls import audit

        _require_persisted(obj)
        ctype = get_content_type(obj)
        principal = self.user_or_group_field
        if self._can_upsert():
            row = self.model(
                permission_id=self._permission_id(perm, ctype),
                **{principal: user_or_group},
                **self._object_kwargs(ctype, obj),
            )
            self._upsert([row])
        else:
            kwargs: dict[str, Any] = {
                "permission": self._permission(perm, ctype),
                principal: user_or_group,
            }
            if not self.is_generic():
                kwargs["content_object"] = obj
            else:
                kwargs["content_type"] = ctype
                kwargs["object_pk"] = str(obj.pk)
                if is_using_default_content_type():
                    kwargs["defaults"] = {"content_object": obj}
            row, _ = self.get_or_create(**kwargs)
        audit.record_grants(
            principal, [user_or_group], [_codename(perm)], ctype, [obj.pk]
        )
        return row

    def assign_perms(
        self, perms: Iterable[_PermType], user_or_group: Any, obj: Model
    ) -> list:
        """Grant several permissions on one object in a single statement."""
        from walls import audit

        _require_persisted(obj)
        ctype = get_content_type(obj)
        principal = self.user_or_group_field
        perms = list(perms)
        if not perms:
            return []
        target = self._object_kwargs(ctype, obj)
        rows = [
            self.model(
                permission_id=self._permission_id(perm, ctype),
                **{principal: user_or_group},
                **target,
            )
            for perm in perms
        ]
        if self._can_upsert():
            self._upsert(rows)
        else:
            rows = [self.assign_perm(perm, user_or_group, obj) for perm in perms]
            return rows
        audit.record_grants(
            principal, [user_or_group], [_codename(p) for p in perms], ctype, [obj.pk]
        )
        return rows

    def bulk_assign_perm(
        self,
        perm: _PermType,
        user_or_group: Any,
        queryset: QuerySet | list,
        ignore_conflicts: bool = False,
    ) -> list:
        """Grant ``perm`` on every object in ``queryset``.

        Returns the rows that were created; objects that already carried the
        grant are skipped.
        """
        from walls import audit

        objects = _instances(queryset)
        if not objects:
            return []
        ctype = get_content_type(
            objects[0] if isinstance(queryset, list) else queryset.model
        )
        permission_id = self._permission_id(perm, ctype)
        principal = self.user_or_group_field
        key = self._object_key()
        already = {
            str(value)
            for value in self.filter(
                **{principal: user_or_group, "permission_id": permission_id},
                **self._objects_filter(obj.pk for obj in objects),
            ).values_list(key, flat=True)
        }
        rows = []
        for obj in objects:
            if str(obj.pk) in already:
                continue
            kwargs: dict[str, Any] = {
                "permission_id": permission_id,
                principal: user_or_group,
            }
            if self.is_generic():
                kwargs["content_type"] = ctype
                kwargs["object_pk"] = str(obj.pk)
            else:
                kwargs["content_object"] = obj
            rows.append(self.model(**kwargs))
        self.bulk_create(rows, ignore_conflicts=ignore_conflicts)
        audit.record_grants(
            principal,
            [user_or_group],
            [_codename(perm)],
            ctype,
            [obj.pk for obj in objects if str(obj.pk) not in already],
        )
        return rows

    def assign_perm_to_many(
        self,
        perm: _PermType,
        users_or_groups: Any,
        obj: Model,
        ignore_conflicts: bool = False,
    ) -> list:
        """Grant ``perm`` on one object to many users or many groups."""
        from walls import audit

        ctype = get_content_type(obj)
        permission_id = self._permission_id(perm, ctype)
        principal = self.user_or_group_field
        kwargs: dict[str, Any] = {"permission_id": permission_id}
        if self.is_generic():
            kwargs["content_type"] = ctype
            kwargs["object_pk"] = str(obj.pk)
        else:
            kwargs["content_object"] = obj
        principals = list(users_or_groups)
        rows = [self.model(**kwargs, **{principal: item}) for item in principals]
        created = self.bulk_create(rows, ignore_conflicts=ignore_conflicts)
        audit.record_grants(principal, principals, [_codename(perm)], ctype, [obj.pk])
        return created

    def assign(self, perm: _PermType, user_or_group: Any, obj: Model) -> Any:
        warnings.warn(
            "UserObjectPermissionManager method 'assign' is being renamed to "
            "'assign_perm'. Update your code accordingly.",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.assign_perm(perm, user_or_group, obj)

    # ----------------------------------------------------------------- remove
    def _delete(self, queryset: QuerySet) -> tuple[int, dict]:
        return queryset.delete()

    def remove_perm(
        self, perm: _PermType, user_or_group: Any, obj: Model
    ) -> tuple[int, dict]:
        """Revoke ``perm`` on ``obj``. Returns Django's ``delete()`` result."""
        return self.remove_perms([perm], user_or_group, obj)

    def remove_perms(
        self, perms: Iterable[_PermType], user_or_group: Any, obj: Model
    ) -> tuple[int, dict]:
        """Revoke several permissions on one object in a single statement."""
        from walls import audit

        _require_persisted(obj)
        ctype = get_content_type(obj)
        principal = self.user_or_group_field
        codenames = [_codename(perm) for perm in perms]
        ids = self._known_permission_ids(perms, ctype)
        if not ids:
            return 0, {}
        result = self._delete(
            self.filter(
                **{principal: user_or_group, "permission_id__in": ids},
                **self._object_filter(obj),
            )
        )
        if result[0]:
            audit.record_revocations(
                principal, [user_or_group], codenames, ctype, [obj.pk]
            )
        return result

    def set_perms(
        self, perms: Iterable[_PermType], user_or_group: Any, obj: Model
    ) -> None:
        """Make ``perms`` the complete set held by ``user_or_group`` on ``obj``.

        Grants that are not listed are revoked. Two statements at most.
        """
        from walls import audit

        _require_persisted(obj)
        ctype = get_content_type(obj)
        principal = self.user_or_group_field
        perms = list(perms)
        keep = [self._permission_id(perm, ctype) for perm in perms]
        stale = self.filter(
            **{principal: user_or_group}, **self._object_filter(obj)
        ).exclude(permission_id__in=keep)
        if self.is_generic():
            stale = stale.filter(content_type=ctype)
        if audit.grants_enabled():
            revoked = list(stale.values_list("permission__codename", flat=True))
            audit.record_revocations(
                principal, [user_or_group], revoked, ctype, [obj.pk]
            )
        self._delete(stale)
        self.assign_perms(perms, user_or_group, obj)

    def bulk_remove_perm(
        self, perm: _PermType, user_or_group: Any, queryset: QuerySet | list
    ) -> tuple[int, dict]:
        """Revoke ``perm`` on every object in ``queryset``."""
        from walls import audit

        if isinstance(queryset, list):
            if not queryset:
                return 0, {}
            ctype = get_content_type(queryset[0])
            pks: Any = [obj.pk for obj in queryset]
        else:
            ctype = get_content_type(queryset.model)
            pks = queryset.values_list("pk", flat=True)
        ids = self._known_permission_ids([perm], ctype)
        if not ids:
            return 0, {}
        principal = self.user_or_group_field
        filters: dict[str, Any] = {principal: user_or_group, "permission_id__in": ids}
        if self.is_generic():
            pks = list(pks)
            filters["object_pk__in"] = [str(pk) for pk in pks]
        elif isinstance(queryset, list):
            filters["content_object_id__in"] = pks
        else:
            filters["content_object__in"] = queryset
            if audit.grants_enabled():
                pks = list(pks)
        if audit.grants_enabled():
            audit.record_revocations(
                principal, [user_or_group], [_codename(perm)], ctype, list(pks)
            )
        return self._delete(self.filter(**filters))

    def remove_perm_from_many(
        self, perm: _PermType, users_or_groups: Any, obj: Model
    ) -> tuple[int, dict]:
        """Revoke ``perm`` on one object from many users or many groups."""
        from walls import audit

        ctype = get_content_type(obj)
        ids = self._known_permission_ids([perm], ctype)
        if not ids:
            return 0, {}
        principal = self.user_or_group_field
        if isinstance(users_or_groups, QuerySet):
            holders: Any = users_or_groups.values_list("pk", flat=True)
        else:
            holders = [item.pk for item in users_or_groups]
        if audit.grants_enabled():
            audit.record_revocations(
                principal, list(users_or_groups), [_codename(perm)], ctype, [obj.pk]
            )
        return self._delete(
            self.filter(
                **{f"{principal}_id__in": holders, "permission_id__in": ids},
                **self._object_filter(obj),
            )
        )

    def _known_permission_ids(
        self, perms: Iterable[_PermType], ctype: Any
    ) -> list[int]:
        ids: list[int] = []
        codenames: list[str] = []
        for perm in perms:
            if isinstance(perm, Permission):
                ids.append(perm.pk)
            else:
                codenames.append(perm)
        if codenames:
            ids.extend(registry.permission_ids(ctype, codenames).values())
        return ids


class UserObjectPermissionManager(BaseObjectPermissionManager):
    """Manager of every user object-permission model."""


class GroupObjectPermissionManager(BaseObjectPermissionManager):
    """Manager of every group object-permission model."""

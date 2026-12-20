"""Object-permission storage.

The abstract bases have exactly the fields and constraints of their
django-guardian counterparts, so swapping the import of an existing *direct*
permission model (``class DocUserObjectPermission(UserObjectPermissionBase)``)
produces no schema migration.
"""

from __future__ import annotations

from typing import Any

from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext_lazy as _

from walls.compat import user_model_label
from walls.ctypes import get_content_type
from walls.managers import GroupObjectPermissionManager, UserObjectPermissionManager


def validate_permission_target(permission: Permission, content_type: Any) -> None:
    """A permission can only be granted on objects of its own content type."""
    # Compare ids first: it costs nothing when the content type is not loaded.
    if getattr(content_type, "pk", None) == permission.content_type_id:
        return
    if content_type != permission.content_type:
        raise ValidationError(
            "Cannot persist permission not designed for this class "
            "(permission's type is %r and object's type is %r)"
            % (permission.content_type, content_type)
        )


class BaseObjectPermission(models.Model):
    """One permission granted on one object.

    Subclasses add ``content_object`` and either ``user`` or ``group``.
    """

    permission = models.ForeignKey(Permission, on_delete=models.CASCADE)

    class Meta:
        abstract = True

    def __str__(self) -> str:
        holder = getattr(self, "user", None) or getattr(self, "group", None)
        return f"{self.content_object} | {holder} | {self.permission.codename}"  # type: ignore[attr-defined]

    def save(self, *args: Any, **kwargs: Any) -> None:
        validate_permission_target(
            self.permission, get_content_type(self.content_object)  # type: ignore[attr-defined]
        )
        super().save(*args, **kwargs)


class BaseGenericObjectPermission(models.Model):
    """Targets any model through the contenttypes framework."""

    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_pk = models.CharField(_("object ID"), max_length=255)
    content_object = GenericForeignKey(fk_field="object_pk")

    class Meta:
        abstract = True
        indexes = [models.Index(fields=["content_type", "object_pk"])]


class UserObjectPermissionBase(BaseObjectPermission):
    """Base for a *direct* user permission model.

    Example::

        class MatterUserObjectPermission(UserObjectPermissionBase):
            content_object = models.ForeignKey(Matter, on_delete=models.CASCADE)

    The attribute must be called ``content_object``.
    """

    user = models.ForeignKey(user_model_label, on_delete=models.CASCADE)

    objects = UserObjectPermissionManager()

    class Meta:
        abstract = True
        unique_together = ["user", "permission", "content_object"]


class UserObjectPermissionAbstract(
    UserObjectPermissionBase, BaseGenericObjectPermission
):
    class Meta(UserObjectPermissionBase.Meta, BaseGenericObjectPermission.Meta):
        abstract = True
        unique_together = ["user", "permission", "object_pk"]


class UserObjectPermission(UserObjectPermissionAbstract):
    """Generic user permissions, used for models without a direct table."""

    id = models.BigAutoField(primary_key=True)

    class Meta(UserObjectPermissionAbstract.Meta):
        abstract = False
        indexes = [
            # "which of these objects can this user reach"
            models.Index(
                fields=["user", "content_type", "object_pk"],
                name="walls_uop_user_ct_obj_idx",
            ),
            # "who holds grants on this object"
            models.Index(
                fields=["content_type", "object_pk"], name="walls_uop_ct_obj_idx"
            ),
        ]


class GroupObjectPermissionBase(BaseObjectPermission):
    """Base for a *direct* group permission model.

    Example::

        class MatterGroupObjectPermission(GroupObjectPermissionBase):
            content_object = models.ForeignKey(Matter, on_delete=models.CASCADE)
    """

    group = models.ForeignKey(Group, on_delete=models.CASCADE)

    objects = GroupObjectPermissionManager()

    class Meta:
        abstract = True
        unique_together = ["group", "permission", "content_object"]


class GroupObjectPermissionAbstract(
    GroupObjectPermissionBase, BaseGenericObjectPermission
):
    class Meta(GroupObjectPermissionBase.Meta, BaseGenericObjectPermission.Meta):
        abstract = True
        unique_together = ["group", "permission", "object_pk"]


class GroupObjectPermission(GroupObjectPermissionAbstract):
    """Generic group permissions, used for models without a direct table."""

    id = models.BigAutoField(primary_key=True)

    class Meta(GroupObjectPermissionAbstract.Meta):
        abstract = False
        indexes = [
            models.Index(
                fields=["group", "content_type", "object_pk"],
                name="walls_gop_group_ct_obj_idx",
            ),
            models.Index(
                fields=["content_type", "object_pk"], name="walls_gop_ct_obj_idx"
            ),
        ]

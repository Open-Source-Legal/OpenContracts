"""Append-only record of who changed access, when, and on whose authority."""

from __future__ import annotations

from typing import Any

from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from walls.compat import user_model_label


class AuditEvent(models.Model):
    """One access-control change.

    Rows are written by Walls itself and are never updated. The ``*_repr``
    columns keep the event readable after the user, group, wall or object it
    refers to has been deleted.
    """

    class Action(models.TextChoices):
        GRANT = "grant", _("Permission granted")
        REVOKE = "revoke", _("Permission revoked")
        WALL_CREATED = "wall_created", _("Wall created")
        WALL_UPDATED = "wall_updated", _("Wall changed")
        WALL_DELETED = "wall_deleted", _("Wall deleted")
        PARTY_ADDED = "party_added", _("Party added to wall")
        PARTY_REMOVED = "party_removed", _("Party removed from wall")
        OBJECT_PROTECTED = "object_protected", _("Object placed behind wall")
        OBJECT_RELEASED = "object_released", _("Object released from wall")

    id = models.BigAutoField(primary_key=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    action = models.CharField(max_length=32, choices=Action.choices, db_index=True)
    actor = models.ForeignKey(
        user_model_label,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text=_("Who made the change. Empty for system changes."),
    )
    actor_repr = models.CharField(max_length=255, blank=True)

    wall = models.ForeignKey(
        "walls.Wall",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="audit_events",
    )
    wall_name = models.CharField(max_length=255, blank=True)

    user = models.ForeignKey(
        user_model_label,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    group = models.ForeignKey(
        Group, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    principal_repr = models.CharField(max_length=255, blank=True)

    content_type = models.ForeignKey(
        ContentType,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    object_pk = models.CharField(max_length=255, blank=True)
    permission = models.CharField(
        max_length=255, blank=True, help_text=_("Permission codename, if any.")
    )
    detail = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = _("audit event")
        verbose_name_plural = _("audit events")
        indexes = [
            models.Index(
                fields=["content_type", "object_pk"], name="walls_audit_ct_obj_idx"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.created_at:%Y-%m-%d %H:%M:%S} {self.action}"

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk is not None and not self._state.adding:
            raise TypeError("AuditEvent rows are append-only and cannot be changed.")
        super().save(*args, **kwargs)

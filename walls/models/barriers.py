"""Ethical walls (information barriers).

A wall never grants anything. It only takes access away, and it wins over
every grant: direct, through a group, through a model-level permission and,
unless ``WALLS_SUPERUSER_BYPASSES_WALLS`` is set, superuser status.

Two kinds exist, matching the two things a conflicts team asks for:

``Wall.Kind.EXCLUDE`` - a *screen*. The listed users and groups are kept
    out of the protected objects. Everybody else is unaffected. Typical use:
    a lateral hire who acted for the other side.

``Wall.Kind.INCLUDE`` - a *restricted matter*. Only the listed users and
    groups may reach the protected objects; everybody else is kept out, no
    matter what they were granted. Typical use: a confidential deal team,
    an internal investigation, a client's outside-counsel guideline.
    Being listed is not a grant: a listed party still needs a permission.

A wall can be limited to certain permissions (``permissions``). Leave it
empty and the wall blocks everything, including read. A wall with no parties
of kind ``INCLUDE`` and only "change"/"delete" permissions is a legal hold:
nobody may alter or remove the protected objects.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from walls.compat import check_constraint, user_model_label
from walls.ctypes import get_content_type


class WallQuerySet(models.QuerySet):
    def in_force(self, at: Any = None) -> WallQuerySet:
        """Walls that are switched on and inside their time window."""
        at = at or timezone.now()
        return self.filter(
            Q(starts_at__isnull=True) | Q(starts_at__lte=at),
            Q(expires_at__isnull=True) | Q(expires_at__gt=at),
            is_active=True,
        )

    def delete(self) -> tuple[int, dict[str, int]]:
        """Delete walls, recording one audit event per wall rather than one
        per party and protected object that goes with it."""
        from walls.signals import deleting

        with deleting(*self.values_list("pk", flat=True)):
            return super().delete()

    delete.alters_data = True  # type: ignore[attr-defined]
    delete.queryset_only = True  # type: ignore[attr-defined]

    def protecting(self, obj: models.Model) -> WallQuerySet:
        """Walls that list ``obj`` directly as a protected object."""
        return self.filter(
            protected_objects__content_type=get_content_type(obj),
            protected_objects__object_pk=str(obj.pk),
        ).distinct()


class Wall(models.Model):
    class Kind(models.TextChoices):
        EXCLUDE = "exclude", _("Screen - listed parties are kept out")
        INCLUDE = "include", _("Restricted - only listed parties may enter")

    name = models.CharField(_("name"), max_length=255, unique=True)
    kind = models.CharField(
        _("kind"), max_length=16, choices=Kind.choices, default=Kind.EXCLUDE
    )
    reason = models.TextField(
        _("reason"),
        blank=True,
        help_text=_("Why the wall exists, e.g. the conflict it answers."),
    )
    reference = models.CharField(
        _("reference"),
        max_length=255,
        blank=True,
        db_index=True,
        help_text=_("Client / matter number or conflict-check id."),
    )
    is_active = models.BooleanField(_("active"), default=True)
    starts_at = models.DateTimeField(_("starts at"), null=True, blank=True)
    expires_at = models.DateTimeField(_("expires at"), null=True, blank=True)
    permissions = models.ManyToManyField(
        Permission,
        blank=True,
        related_name="+",
        verbose_name=_("blocked permissions"),
        help_text=_("Leave empty to block every permission, including read."),
    )
    created_by = models.ForeignKey(
        user_model_label,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = WallQuerySet.as_manager()

    class Meta:
        ordering = ["name"]
        verbose_name = _("ethical wall")
        verbose_name_plural = _("ethical walls")
        indexes = [
            models.Index(
                fields=["is_active", "kind"], name="walls_wall_active_kind_idx"
            ),
        ]

    def __str__(self) -> str:
        return self.name

    # -- state ---------------------------------------------------------------
    def is_in_force(self, at: Any = None) -> bool:
        at = at or timezone.now()
        return bool(
            self.is_active
            and (self.starts_at is None or self.starts_at <= at)
            and (self.expires_at is None or self.expires_at > at)
        )

    def clean(self) -> None:
        from django.core.exceptions import ValidationError

        if self.starts_at and self.expires_at and self.expires_at <= self.starts_at:
            raise ValidationError(
                {"expires_at": _("A wall must expire after it starts.")}
            )

    def delete(self, *args: Any, **kwargs: Any) -> Any:
        from walls.signals import deleting

        with deleting(self.pk):
            return super().delete(*args, **kwargs)

    # -- parties -------------------------------------------------------------
    def add_parties(self, *principals: Any, note: str = "") -> list[WallParty]:
        """List users and/or groups on the wall. Already listed ones are kept."""
        from walls import audit
        from walls.utils import get_identity

        users, groups = _split_principals(principals, get_identity)
        known_users = set(
            self.parties.filter(user__in=users).values_list("user_id", flat=True)
        )
        known_groups = set(
            self.parties.filter(group__in=groups).values_list("group_id", flat=True)
        )
        actor = audit.current_actor()
        new = [
            WallParty(wall=self, user=user, note=note, added_by=actor)
            for user in users
            if user.pk not in known_users
        ] + [
            WallParty(wall=self, group=group, note=note, added_by=actor)
            for group in groups
            if group.pk not in known_groups
        ]
        created = WallParty.objects.bulk_create(new)
        audit.record_wall_parties(self, created, added=True)
        return created

    def remove_parties(self, *principals: Any) -> int:
        from walls import audit
        from walls.signals import recorded_by_caller
        from walls.utils import get_identity

        users, groups = _split_principals(principals, get_identity)
        doomed = list(
            self.parties.filter(Q(user__in=users) | Q(group__in=groups)).select_related(
                "user", "group"
            )
        )
        if not doomed:
            return 0
        with recorded_by_caller():
            WallParty.objects.filter(pk__in=[party.pk for party in doomed]).delete()
        audit.record_wall_parties(self, doomed, added=False)
        return len(doomed)

    # -- protected objects ---------------------------------------------------
    def protect(self, *targets: Any) -> list[WallObject]:
        """Put objects behind the wall.

        Each target is a model instance, a list of instances or a queryset.
        Objects that are already protected are left alone.
        """
        from walls import audit

        wanted = _target_keys(targets)
        if not wanted:
            return []
        known = set(
            self.protected_objects.filter(
                content_type_id__in={ctype_id for ctype_id, _ in wanted}
            ).values_list("content_type_id", "object_pk")
        )
        created = WallObject.objects.bulk_create(
            WallObject(wall=self, content_type_id=ctype_id, object_pk=object_pk)
            for ctype_id, object_pk in wanted
            if (ctype_id, object_pk) not in known
        )
        audit.record_wall_objects(self, created, added=True)
        return created

    def unprotect(self, *targets: Any) -> int:
        from walls import audit
        from walls.signals import recorded_by_caller

        wanted = _target_keys(targets)
        doomed = [
            row
            for row in self.protected_objects.filter(
                content_type_id__in={ctype_id for ctype_id, _ in wanted}
            )
            if (row.content_type_id, row.object_pk) in wanted
        ]
        if not doomed:
            return 0
        with recorded_by_caller():
            WallObject.objects.filter(pk__in=[row.pk for row in doomed]).delete()
        audit.record_wall_objects(self, doomed, added=False)
        return len(doomed)


def _split_principals(
    principals: Iterable[Any], get_identity: Any
) -> tuple[list, list]:
    users: list[Any] = []
    groups: list[Any] = []
    for principal in principals:
        items = (
            list(principal)
            if isinstance(principal, (list, tuple, set, models.QuerySet))
            else [principal]
        )
        for item in items:
            user, group = get_identity(item)
            (users if user is not None else groups).append(user or group)
    return users, groups


def _target_keys(targets: Iterable[Any]) -> dict[tuple[int, str], None]:
    """Ordered, de-duplicated ``(content_type_id, object_pk)`` keys."""
    keys: dict[tuple[int, str], None] = {}
    for target in targets:
        if isinstance(target, models.QuerySet):
            ctype_id = get_content_type(target.model).pk
            for pk in target.values_list("pk", flat=True):
                keys[(ctype_id, str(pk))] = None
        elif isinstance(target, (list, tuple, set)):
            for obj in target:
                keys[(get_content_type(obj).pk, str(obj.pk))] = None
        else:
            keys[(get_content_type(target).pk, str(target.pk))] = None
    return keys


class WallParty(models.Model):
    """A user or a group named on a wall.

    On a screen (``EXCLUDE``) the party is kept out; on a restricted wall
    (``INCLUDE``) the party is one of the few allowed in. Naming a group
    covers every member of it, now and in the future.
    """

    wall = models.ForeignKey(Wall, on_delete=models.CASCADE, related_name="parties")
    user = models.ForeignKey(
        user_model_label,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="wall_parties",
    )
    group = models.ForeignKey(
        Group,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="wall_parties",
    )
    note = models.CharField(_("note"), max_length=255, blank=True)
    added_by = models.ForeignKey(
        user_model_label,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("wall party")
        verbose_name_plural = _("wall parties")
        constraints = [
            check_constraint(
                Q(user__isnull=False, group__isnull=True)
                | Q(user__isnull=True, group__isnull=False),
                name="walls_party_user_xor_group",
            ),
            models.UniqueConstraint(
                fields=["wall", "user"],
                condition=Q(user__isnull=False),
                name="walls_party_unique_user",
            ),
            models.UniqueConstraint(
                fields=["wall", "group"],
                condition=Q(group__isnull=False),
                name="walls_party_unique_group",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.wall} | {self.principal}"

    @property
    def principal(self) -> Any:
        return self.user if self.user_id is not None else self.group


class WallObject(models.Model):
    """An object that sits behind a wall."""

    wall = models.ForeignKey(
        Wall, on_delete=models.CASCADE, related_name="protected_objects"
    )
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_pk = models.CharField(_("object ID"), max_length=255)
    content_object = GenericForeignKey(fk_field="object_pk")
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("protected object")
        verbose_name_plural = _("protected objects")
        constraints = [
            models.UniqueConstraint(
                fields=["wall", "content_type", "object_pk"],
                name="walls_object_unique",
            ),
        ]
        indexes = [
            models.Index(
                fields=["content_type", "object_pk"], name="walls_object_ct_obj_idx"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.wall} | {self.content_type} #{self.object_pk}"

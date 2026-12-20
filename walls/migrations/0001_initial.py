import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models

import walls.compat


class Migration(migrations.Migration):

    initial = True

    dependencies = [
        ("auth", "0012_alter_user_first_name_max_length"),
        ("contenttypes", "0002_remove_content_type_name"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="Wall",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "name",
                    models.CharField(max_length=255, unique=True, verbose_name="name"),
                ),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("exclude", "Screen - listed parties are kept out"),
                            ("include", "Restricted - only listed parties may enter"),
                        ],
                        default="exclude",
                        max_length=16,
                        verbose_name="kind",
                    ),
                ),
                (
                    "reason",
                    models.TextField(
                        blank=True,
                        help_text="Why the wall exists, e.g. the conflict it answers.",
                        verbose_name="reason",
                    ),
                ),
                (
                    "reference",
                    models.CharField(
                        blank=True,
                        db_index=True,
                        help_text="Client / matter number or conflict-check id.",
                        max_length=255,
                        verbose_name="reference",
                    ),
                ),
                ("is_active", models.BooleanField(default=True, verbose_name="active")),
                (
                    "starts_at",
                    models.DateTimeField(
                        blank=True, null=True, verbose_name="starts at"
                    ),
                ),
                (
                    "expires_at",
                    models.DateTimeField(
                        blank=True, null=True, verbose_name="expires at"
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "created_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "permissions",
                    models.ManyToManyField(
                        blank=True,
                        help_text="Leave empty to block every permission, including read.",
                        related_name="+",
                        to="auth.permission",
                        verbose_name="blocked permissions",
                    ),
                ),
            ],
            options={
                "verbose_name": "ethical wall",
                "verbose_name_plural": "ethical walls",
                "ordering": ["name"],
            },
        ),
        migrations.CreateModel(
            name="AuditEvent",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                (
                    "created_at",
                    models.DateTimeField(
                        db_index=True, default=django.utils.timezone.now
                    ),
                ),
                (
                    "action",
                    models.CharField(
                        choices=[
                            ("grant", "Permission granted"),
                            ("revoke", "Permission revoked"),
                            ("wall_created", "Wall created"),
                            ("wall_updated", "Wall changed"),
                            ("wall_deleted", "Wall deleted"),
                            ("party_added", "Party added to wall"),
                            ("party_removed", "Party removed from wall"),
                            ("object_protected", "Object placed behind wall"),
                            ("object_released", "Object released from wall"),
                        ],
                        db_index=True,
                        max_length=32,
                    ),
                ),
                ("actor_repr", models.CharField(blank=True, max_length=255)),
                ("wall_name", models.CharField(blank=True, max_length=255)),
                ("principal_repr", models.CharField(blank=True, max_length=255)),
                ("object_pk", models.CharField(blank=True, max_length=255)),
                (
                    "permission",
                    models.CharField(
                        blank=True,
                        help_text="Permission codename, if any.",
                        max_length=255,
                    ),
                ),
                ("detail", models.JSONField(blank=True, default=dict)),
                (
                    "actor",
                    models.ForeignKey(
                        blank=True,
                        help_text="Who made the change. Empty for system changes.",
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "content_type",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="contenttypes.contenttype",
                    ),
                ),
                (
                    "group",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="auth.group",
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "wall",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="audit_events",
                        to="walls.wall",
                    ),
                ),
            ],
            options={
                "verbose_name": "audit event",
                "verbose_name_plural": "audit events",
                "ordering": ["-created_at", "-id"],
            },
        ),
        migrations.CreateModel(
            name="WallObject",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "object_pk",
                    models.CharField(max_length=255, verbose_name="object ID"),
                ),
                ("added_at", models.DateTimeField(auto_now_add=True)),
                (
                    "content_type",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        to="contenttypes.contenttype",
                    ),
                ),
                (
                    "wall",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="protected_objects",
                        to="walls.wall",
                    ),
                ),
            ],
            options={
                "verbose_name": "protected object",
                "verbose_name_plural": "protected objects",
            },
        ),
        migrations.CreateModel(
            name="WallParty",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "note",
                    models.CharField(blank=True, max_length=255, verbose_name="note"),
                ),
                ("added_at", models.DateTimeField(auto_now_add=True)),
                (
                    "added_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "group",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="wall_parties",
                        to="auth.group",
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="wall_parties",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "wall",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="parties",
                        to="walls.wall",
                    ),
                ),
            ],
            options={
                "verbose_name": "wall party",
                "verbose_name_plural": "wall parties",
            },
        ),
        migrations.CreateModel(
            name="GroupObjectPermission",
            fields=[
                (
                    "object_pk",
                    models.CharField(max_length=255, verbose_name="object ID"),
                ),
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                (
                    "content_type",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        to="contenttypes.contenttype",
                    ),
                ),
                (
                    "group",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, to="auth.group"
                    ),
                ),
                (
                    "permission",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        to="auth.permission",
                    ),
                ),
            ],
            options={
                "abstract": False,
                "indexes": [
                    models.Index(
                        fields=["group", "content_type", "object_pk"],
                        name="walls_gop_group_ct_obj_idx",
                    ),
                    models.Index(
                        fields=["content_type", "object_pk"],
                        name="walls_gop_ct_obj_idx",
                    ),
                ],
                "unique_together": {("group", "permission", "object_pk")},
            },
        ),
        migrations.CreateModel(
            name="UserObjectPermission",
            fields=[
                (
                    "object_pk",
                    models.CharField(max_length=255, verbose_name="object ID"),
                ),
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                (
                    "content_type",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        to="contenttypes.contenttype",
                    ),
                ),
                (
                    "permission",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        to="auth.permission",
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "abstract": False,
                "indexes": [
                    models.Index(
                        fields=["user", "content_type", "object_pk"],
                        name="walls_uop_user_ct_obj_idx",
                    ),
                    models.Index(
                        fields=["content_type", "object_pk"],
                        name="walls_uop_ct_obj_idx",
                    ),
                ],
                "unique_together": {("user", "permission", "object_pk")},
            },
        ),
        migrations.AddIndex(
            model_name="wall",
            index=models.Index(
                fields=["is_active", "kind"], name="walls_wall_active_kind_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="auditevent",
            index=models.Index(
                fields=["content_type", "object_pk"], name="walls_audit_ct_obj_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="wallobject",
            index=models.Index(
                fields=["content_type", "object_pk"], name="walls_object_ct_obj_idx"
            ),
        ),
        migrations.AddConstraint(
            model_name="wallobject",
            constraint=models.UniqueConstraint(
                fields=("wall", "content_type", "object_pk"), name="walls_object_unique"
            ),
        ),
        migrations.AddConstraint(
            model_name="wallparty",
            constraint=walls.compat.check_constraint(
                models.Q(
                    models.Q(("group__isnull", True), ("user__isnull", False)),
                    models.Q(("group__isnull", False), ("user__isnull", True)),
                    _connector="OR",
                ),
                name="walls_party_user_xor_group",
            ),
        ),
        migrations.AddConstraint(
            model_name="wallparty",
            constraint=models.UniqueConstraint(
                condition=models.Q(("user__isnull", False)),
                fields=("wall", "user"),
                name="walls_party_unique_user",
            ),
        ),
        migrations.AddConstraint(
            model_name="wallparty",
            constraint=models.UniqueConstraint(
                condition=models.Q(("group__isnull", False)),
                fields=("wall", "group"),
                name="walls_party_unique_group",
            ),
        ),
    ]

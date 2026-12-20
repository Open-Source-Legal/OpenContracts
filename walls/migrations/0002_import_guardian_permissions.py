"""Carry django-guardian's generic object permissions over to Walls.

Runs once, when a project that used django-guardian first migrates Walls.
Rows are *copied* from ``guardian_userobjectpermission`` and
``guardian_groupobjectpermission``; the guardian tables are left untouched so
the switch can be undone. Remove them afterwards with
``manage.py walls_drop_guardian_tables``.

Direct permission tables (``class XUserObjectPermission(UserObjectPermissionBase)``)
belong to the app that declares them and need no migration at all.

On a database that never had django-guardian this migration does nothing.
"""

from django.db import migrations, router

_TABLES = (
    ("guardian_userobjectpermission", "UserObjectPermission", "user_id"),
    ("guardian_groupobjectpermission", "GroupObjectPermission", "group_id"),
)


def import_guardian_permissions(apps, schema_editor):
    connection = schema_editor.connection
    quote = connection.ops.quote_name
    with connection.cursor() as cursor:
        existing = set(connection.introspection.table_names(cursor))
        for source, model_name, principal in _TABLES:
            model = apps.get_model("walls", model_name)
            if source not in existing or not router.allow_migrate_model(
                connection.alias, model
            ):
                continue
            columns = ", ".join(
                quote(name)
                for name in (principal, "permission_id", "content_type_id", "object_pk")
            )
            src, dst, who = quote(source), quote(model._meta.db_table), quote(principal)
            cursor.execute(
                f"INSERT INTO {dst} ({columns}) "
                f"SELECT {columns} FROM {src} "
                f"WHERE NOT EXISTS ("
                f"SELECT 1 FROM {dst} existing "
                f"WHERE existing.{who} = {src}.{who} "
                f"AND existing.{quote('permission_id')} = {src}.{quote('permission_id')} "
                f"AND existing.{quote('object_pk')} = {src}.{quote('object_pk')})"
            )


class Migration(migrations.Migration):

    dependencies = [("walls", "0001_initial")]

    operations = [
        migrations.RunPython(import_guardian_permissions, migrations.RunPython.noop),
    ]

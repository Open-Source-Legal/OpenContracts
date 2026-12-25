"""Finish the move from django-guardian to Django Walls on an existing install.

``walls.0002`` copies guardian's two generic tables and keeps the originals, so
that the switch can be undone. On a database that really used guardian, that
leaves two things to put right. Both steps do nothing on a new database.

1. **Owner grants nobody reads.** Until it was rewritten, ``corpuses.0028``
   granted ``permission_corpus`` to every corpus owner in guardian's *generic*
   table. A corpus has its own grant table and only that one is read, so those
   owners never saw the permission in ``myPermissions``. Their grants move to
   ``CorpusUserObjectPermission``. Only the *current* owner's grant is moved:
   ownership already allows everything, so nobody gains access here. The rest
   (deleted corpuses, former owners) never had an effect and are removed from
   the Walls copy; guardian's table still has them.

2. **Foreign keys that block deletes.** Django cascades in Python, and only
   through installed models. With guardian gone, its tables still reference
   users, groups, permissions and content types, so PostgreSQL refuses to
   delete any of those that has a guardian row. The database now cascades
   instead, which also keeps the tables as guardian would have left them.

Reversing restores guardian's own foreign keys. See
``docs/permissioning/django_walls.md`` for upgrading and rolling back.
"""

from django.db import migrations

from opencontractserver.shared.db_portability import POSTGRESQL

GUARDIAN_TABLES = ("guardian_userobjectpermission", "guardian_groupobjectpermission")


def move_owner_grants(apps, schema_editor):
    Corpus = apps.get_model("corpuses", "Corpus")
    CorpusGrant = apps.get_model("corpuses", "CorpusUserObjectPermission")
    GenericGrant = apps.get_model("walls", "UserObjectPermission")

    misfiled = GenericGrant.objects.filter(
        permission__codename="permission_corpus",
        content_type__app_label="corpuses",
        content_type__model="corpus",
    )
    held = {
        (object_pk, user_id): permission_id
        for object_pk, user_id, permission_id in misfiled.values_list(
            "object_pk", "user_id", "permission_id"
        )
    }
    if not held:
        return

    owners = Corpus.objects.values_list("pk", "creator_id")
    CorpusGrant.objects.bulk_create(
        (
            CorpusGrant(
                content_object_id=pk,
                user_id=creator_id,
                permission_id=held[str(pk), creator_id],
            )
            for pk, creator_id in owners.iterator(chunk_size=500)
            if (str(pk), creator_id) in held
        ),
        batch_size=500,
        ignore_conflicts=True,
    )
    misfiled.delete()


def _recreate_guardian_foreign_keys(schema_editor, on_delete):
    connection = schema_editor.connection
    if connection.vendor != POSTGRESQL:
        # The lite profile's SQLite came after guardian and never had its tables.
        return
    quote = schema_editor.quote_name
    with connection.cursor() as cursor:
        present = connection.introspection.table_names(cursor)
        for table in GUARDIAN_TABLES:
            if table not in present:
                continue
            constraints = connection.introspection.get_constraints(cursor, table)
            changes = []
            for name, constraint in constraints.items():
                if not constraint["foreign_key"]:
                    continue
                (column,) = constraint["columns"]
                target_table, target_column = constraint["foreign_key"]
                changes += [
                    f"DROP CONSTRAINT {quote(name)}",
                    f"ADD CONSTRAINT {quote(name)} FOREIGN KEY ({quote(column)}) "
                    f"REFERENCES {quote(target_table)} ({quote(target_column)}) "
                    f"{on_delete} DEFERRABLE INITIALLY DEFERRED",
                ]
            if changes:
                cursor.execute(f"ALTER TABLE {quote(table)} {', '.join(changes)}")


def let_guardian_rows_cascade(apps, schema_editor):
    _recreate_guardian_foreign_keys(schema_editor, "ON DELETE CASCADE")


def restore_guardian_foreign_keys(apps, schema_editor):
    _recreate_guardian_foreign_keys(schema_editor, "ON DELETE NO ACTION")


class Migration(migrations.Migration):

    dependencies = [
        ("corpuses", "0063_drop_duplicate_indexes"),
        ("walls", "0002_import_guardian_permissions"),
    ]

    operations = [
        # The owners keep their grants on reversal: they are entitled to them.
        migrations.RunPython(move_owner_grants, migrations.RunPython.noop),
        # Last, because it locks the users table until the transaction ends.
        migrations.RunPython(let_guardian_rows_cascade, restore_guardian_foreign_keys),
    ]

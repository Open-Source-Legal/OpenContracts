"""Finish the move from django-guardian to Django Walls on an existing install.

``walls.0002`` copies guardian's two generic tables and keeps the originals, so
that the switch can be undone. On a database that really used guardian, that
leaves two things to put right. Both steps do nothing on a new database.

1. **Owner grants nobody reads.** Until it was rewritten, ``corpuses.0028``
   granted ``permission_corpus`` to every corpus owner in guardian's *generic*
   table. A corpus has its own grant table and only that one is read, so those
   owners never saw the permission in ``myPermissions``. Their grants move to
   ``CorpusUserObjectPermission``. Only the *current* owner's grant is moved:
   ownership already allows everything, so nobody gains access here. Each new
   grant is an entry in the audit trail, like any other. The rest (deleted
   corpuses, former owners) never had an effect and are removed from the Walls
   copy. Check guardian's originals too, since an earlier Walls release may
   already have deleted the copy with ``remove_unread_grants``.

2. **Foreign keys that block deletes.** Django cascades in Python, and only
   through installed models. With guardian gone, its tables still reference
   users, groups, permissions and content types, so PostgreSQL refuses to
   delete any of those that has a guardian row. The database now cascades
   instead, which also keeps the tables as guardian would have left them.

Reversing restores guardian's own foreign keys. See
``docs/permissioning/django_walls.md`` for upgrading and rolling back.
"""

from itertools import batched

from django.conf import settings
from django.db import migrations
from django.db.models import Exists, OuterRef

from opencontractserver.shared.db_portability import POSTGRESQL

CODENAME = "permission_corpus"
BATCH_SIZE = 500
GUARDIAN_USER_TABLE = "guardian_userobjectpermission"
GUARDIAN_TABLES = (GUARDIAN_USER_TABLE, "guardian_groupobjectpermission")


def move_owner_grants(apps, schema_editor):
    connection = schema_editor.connection
    alias = connection.alias
    Permission = apps.get_model("auth", "Permission")
    Corpus = apps.get_model("corpuses", "Corpus")
    CorpusGrant = apps.get_model("corpuses", "CorpusUserObjectPermission")
    GenericGrant = apps.get_model("walls", "UserObjectPermission")
    AuditEvent = apps.get_model("walls", "AuditEvent")

    permission = (
        Permission.objects.using(alias)
        .filter(
            codename=CODENAME,
            content_type__app_label="corpuses",
            content_type__model="corpus",
        )
        .first()
    )
    if permission is None:
        # On a fresh database Django creates permissions after migrations.
        return

    misfiled = GenericGrant.objects.using(alias).filter(
        permission_id=permission.pk, content_type_id=permission.content_type_id
    )
    held = set(misfiled.values_list("object_pk", "user_id").iterator())
    # Cleanup can stop between batches. Either table may have grants the other
    # lacks, and guardian's originals must remain available for rollback.
    with connection.cursor() as cursor:
        if GUARDIAN_USER_TABLE in connection.introspection.table_names(cursor):
            cursor.execute(
                f"SELECT object_pk, user_id FROM {GUARDIAN_USER_TABLE} "
                "WHERE permission_id = %s AND content_type_id = %s",
                [permission.pk, permission.content_type_id],
            )
            held.update(cursor)
    if not held:
        return

    already_granted = CorpusGrant.objects.using(alias).filter(
        content_object_id=OuterRef("pk"),
        user_id=OuterRef("creator_id"),
        permission_id=permission.pk,
    )
    owners = (
        Corpus.objects.using(alias)
        .filter(~Exists(already_granted))
        .values_list("pk", "creator_id", "creator__slug", "creator__username")
    )
    missing = [
        # The name is what str(user) returns, which historical models don't have.
        (pk, creator_id, slug or username)
        for pk, creator_id, slug, username in owners.iterator(chunk_size=BATCH_SIZE)
        if (str(pk), creator_id) in held
    ]
    for batch in batched(missing, BATCH_SIZE):
        CorpusGrant.objects.using(alias).bulk_create(
            [
                CorpusGrant(
                    content_object_id=pk,
                    user_id=creator_id,
                    permission_id=permission.pk,
                )
                for pk, creator_id, _ in batch
            ],
            ignore_conflicts=True,
        )
        if settings.WALLS_AUDIT_GRANTS:
            # walls.audit would write through today's models, to "default".
            AuditEvent.objects.using(alias).bulk_create(
                AuditEvent(
                    action="grant",
                    user_id=creator_id,
                    principal_repr=name,
                    content_type_id=permission.content_type_id,
                    object_pk=str(pk),
                    permission=CODENAME,
                )
                for pk, creator_id, name in batch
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

"""Drop the grant tables of assignments.

No access rule reads them, and nothing has been written there since 4.0.0.

Reversing makes the tables again, empty. Release 4.0.0 needs them: without them it can
delete neither such a row nor a user. See "Rolling back" in
``docs/permissioning/django_walls.md``.
"""

from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [("users", "0036_audit_trail_is_append_only")]

    operations = [
        migrations.DeleteModel(name="AssignmentUserObjectPermission"),
        migrations.DeleteModel(name="AssignmentGroupObjectPermission"),
    ]

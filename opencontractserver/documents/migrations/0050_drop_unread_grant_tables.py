"""Drop the grant tables of document paths.

No access rule reads them, and nothing has been written there since 4.0.0.

Reversing makes the tables again, empty. Release 4.0.0 needs them: without them it can
delete neither such a row nor a user. See "Rolling back" in
``docs/permissioning/django_walls.md``.
"""

from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [("documents", "0049_preferred_embedders_help_text")]

    operations = [
        migrations.DeleteModel(name="DocumentPathUserObjectPermission"),
        migrations.DeleteModel(name="DocumentPathGroupObjectPermission"),
    ]

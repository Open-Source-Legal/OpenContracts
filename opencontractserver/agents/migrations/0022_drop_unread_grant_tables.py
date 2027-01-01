"""Drop the grant tables of agents.

No access rule reads them, and nothing has been written there since 4.0.0.

Reversing makes the tables again, empty. Release 4.0.0 needs them: without them it can
delete neither such a row nor a user. See "Rolling back" in
``docs/permissioning/django_walls.md``.
"""

from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [("agents", "0021_drop_duplicate_indexes")]

    operations = [
        migrations.DeleteModel(name="AgentConfigurationUserObjectPermission"),
        migrations.DeleteModel(name="AgentConfigurationGroupObjectPermission"),
    ]

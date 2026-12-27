"""Take login names out of stored moderation notifications.

``actor`` names the moderator. The username beside it can be an email address.
"""

from django.db import migrations

KEY = "moderator_username"
BATCH_SIZE = 1000


def drop_moderator_username(apps, schema_editor):
    Notification = apps.get_model("notifications", "Notification")
    rows = Notification.objects.using(schema_editor.connection.alias)
    batch = []
    for row in rows.filter(data__has_key=KEY).only("data").iterator(BATCH_SIZE):
        del row.data[KEY]
        batch.append(row)
        if len(batch) == BATCH_SIZE:
            rows.bulk_update(batch, ["data"])
            batch = []
    rows.bulk_update(batch, ["data"])


class Migration(migrations.Migration):
    dependencies = [("notifications", "0008_drop_duplicate_indexes")]

    operations = [
        migrations.RunPython(drop_moderator_username, migrations.RunPython.noop)
    ]

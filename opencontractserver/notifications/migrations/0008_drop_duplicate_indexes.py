"""Drop indexes that repeat another index on the same columns.

The foreign key, ``db_index`` or unique constraint of each field keeps its own.
"""

from django.contrib.postgres.operations import RemoveIndexConcurrently
from django.db import migrations

DUPLICATES = {
    "notification": [
        "notificatio_convers_8949ec_idx",
        "notificatio_message_7acb35_idx",
    ],
}


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("notifications", "0007_notification_analysis_idempotency_constraint")
    ]

    operations = [
        RemoveIndexConcurrently(model, name)
        for model, names in DUPLICATES.items()
        for name in names
    ]

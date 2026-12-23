"""Drop indexes that repeat another index on the same columns.

The foreign key, ``db_index`` or unique constraint of each field keeps its own.
"""

from django.contrib.postgres.operations import RemoveIndexConcurrently
from django.db import migrations

DUPLICATES = {
    "agentactionresult": ["agents_agen_status_0477f1_idx"],
}


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("agents", "0020_corpusmemoryrevision")]

    operations = [
        RemoveIndexConcurrently(model, name)
        for model, names in DUPLICATES.items()
        for name in names
    ]

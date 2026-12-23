"""Drop indexes that repeat another index on the same columns.

The foreign key, ``db_index`` or unique constraint of each field keeps its own.
"""

from django.contrib.postgres.operations import RemoveIndexConcurrently
from django.db import migrations

from opencontractserver.shared.db_portability import PostgresRunSQL

DUPLICATES = {
    "datacell": ["extracts_da_documen_2ce84c_idx"],
}


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("extracts", "0030_source_permission_hot_path_indexes")]

    operations = [
        RemoveIndexConcurrently(model, name)
        for model, names in DUPLICATES.items()
        for name in names
    ] + [
        # Both repeat the unique constraint that Django puts on the relation.
        migrations.RunSQL(
            "DROP INDEX CONCURRENTLY IF EXISTS idx_datacell_sources_forward",
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_datacell_sources_forward "
            "ON extracts_datacell_sources (datacell_id, annotation_id)",
        ),
        PostgresRunSQL(
            "ALTER TABLE extracts_datacell_sources "
            "DROP CONSTRAINT IF EXISTS unique_datacell_annotation",
            "ALTER TABLE extracts_datacell_sources "
            "ADD CONSTRAINT unique_datacell_annotation UNIQUE (datacell_id, annotation_id)",
        ),
    ]

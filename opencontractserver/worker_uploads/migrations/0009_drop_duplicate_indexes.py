"""Drop indexes that repeat another index on the same columns.

The foreign key, ``db_index`` or unique constraint of each field keeps its own.
"""

from django.contrib.postgres.operations import RemoveIndexConcurrently
from django.db import migrations

DUPLICATES = {
    "workeraccount": ["worker_uplo_name_7f93db_idx", "worker_uplo_is_acti_f924a9_idx"],
    "workerdocumentupload": ["worker_uplo_corpus__c75c7b_idx"],
}


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("worker_uploads", "0008_ingestion_run_policy")]

    operations = [
        RemoveIndexConcurrently(model, name)
        for model, names in DUPLICATES.items()
        for name in names
    ]

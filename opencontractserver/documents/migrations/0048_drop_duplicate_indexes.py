"""Drop indexes that repeat another index on the same columns.

The foreign key, ``db_index`` or unique constraint of each field keeps its own.
"""

from django.contrib.postgres.operations import RemoveIndexConcurrently
from django.db import migrations

DUPLICATES = {
    "document": ["documents_d_creator_a6b2c0_idx"],
    "documentpath": ["documents_d_path_0ec51e_idx", "documents_d_creator_a09abd_idx"],
    "documentrelationship": [
        "documents_d_source__a6939d_idx",
        "documents_d_target__84a3d2_idx",
        "documents_d_annotat_2c6ad8_idx",
        "documents_d_creator_51e304_idx",
        "documents_d_corpus__581d7b_idx",
    ],
    "documentsummaryrevision": [
        "documents_d_author__c3c284_idx",
        "documents_d_created_388996_idx",
    ],
    "ingestionsource": ["documents_i_active_3f1b2a_idx"],
}


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("documents", "0047_one_corpus_per_document")]

    operations = [
        RemoveIndexConcurrently(model, name)
        for model, names in DUPLICATES.items()
        for name in names
    ]

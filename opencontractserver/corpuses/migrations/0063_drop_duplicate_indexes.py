"""Drop indexes that repeat another index on the same columns.

The foreign key, ``db_index`` or unique constraint of each field keeps its own.
"""

from django.contrib.postgres.operations import RemoveIndexConcurrently
from django.db import migrations

DUPLICATES = {
    "artifact": ["corpuses_ar_corpus__364699_idx", "corpuses_ar_slug_cb67a9_idx"],
    "corpus": [
        "corpuses_co_title_3c42f5_idx",
        "corpuses_co_label_s_d51247_idx",
        "corpuses_co_creator_2c49a2_idx",
        "corpuses_co_user_lo_e254ea_idx",
    ],
    "corpusfolder": ["corpuses_co_creator_b472ce_idx"],
    "corpusvote": ["corpuses_co_creator_912c61_idx", "corpuses_co_session_4e4eaf_idx"],
}


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("corpuses", "0062_corpus_parent_set_null")]

    operations = [
        RemoveIndexConcurrently(model, name)
        for model, names in DUPLICATES.items()
        for name in names
    ]

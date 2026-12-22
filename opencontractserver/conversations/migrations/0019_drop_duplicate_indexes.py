"""Drop indexes that repeat another index on the same columns.

The foreign key, ``db_index`` or unique constraint of each field keeps its own.
"""

from django.contrib.postgres.operations import RemoveIndexConcurrently
from django.db import migrations

DUPLICATES = {
    "conversationvote": ["conversatio_creator_03f75f_idx"],
    "corpusmoderator": [
        "conversatio_corpus__f5a4cf_idx",
        "conversatio_user_id_22d6dc_idx",
    ],
    "messagevote": ["conversatio_creator_c9df95_idx"],
    "moderationaction": [
        "conversatio_convers_3050ee_idx",
        "conversatio_message_0b4080_idx",
        "conversatio_moderat_ddce29_idx",
    ],
    "userreputation": ["conversatio_user_id_72cc6b_idx"],
}


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("conversations", "0018_conversation_memory_curated")]

    operations = [
        RemoveIndexConcurrently(model, name)
        for model, names in DUPLICATES.items()
        for name in names
    ]

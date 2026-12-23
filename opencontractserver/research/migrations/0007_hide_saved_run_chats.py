"""Take the chats that research runs used to save out of view.

Each run saved a chat "Chat about <corpus>" with the arguments of every tool
call, the text of the report among them, and whoever started the run could read
it whatever happened to the report. Runs no longer save one. These are deleted
the way a user deletes a chat, so an administrator can still restore them.
"""

from django.db import migrations
from django.utils import timezone

# What the worker sent as the first message of every run.
KICKOFF = "Execute the research task described in your instructions."


def hide_saved_run_chats(apps, schema_editor):
    ChatMessage = apps.get_model("conversations", "ChatMessage")
    Conversation = apps.get_model("conversations", "Conversation")
    runs = Conversation._base_manager.filter(
        deleted_at__isnull=True,
        pk__in=ChatMessage._base_manager.filter(
            content=KICKOFF, msg_type="HUMAN"
        ).values("conversation_id"),
    )
    ids = list(runs.values_list("pk", flat=True))
    now = timezone.now()
    ChatMessage._base_manager.filter(
        conversation_id__in=ids, deleted_at__isnull=True
    ).update(deleted_at=now)
    Conversation._base_manager.filter(pk__in=ids).update(deleted_at=now)


class Migration(migrations.Migration):

    dependencies = [
        ("conversations", "0019_drop_duplicate_indexes"),
        ("research", "0006_researchreport_source_records"),
    ]

    operations = [
        migrations.RunPython(hide_saved_run_chats, migrations.RunPython.noop),
    ]

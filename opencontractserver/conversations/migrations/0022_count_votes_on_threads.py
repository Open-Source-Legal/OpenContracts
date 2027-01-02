"""Count the votes that threads have already.

Votes on threads were stored, but ``upvote_count`` and ``downvote_count`` stayed 0.
"""

from django.db import migrations
from django.db.models import Count, Q


def count_votes(apps, schema_editor):
    using = schema_editor.connection.alias
    conversations = apps.get_model("conversations", "Conversation")._base_manager
    votes = apps.get_model("conversations", "ConversationVote")._base_manager
    counts = votes.using(using).values("conversation_id").annotate(
        upvotes=Count("pk", filter=Q(vote_type="upvote")),
        downvotes=Count("pk", filter=Q(vote_type="downvote")),
    )
    for thread in counts.order_by():
        conversations.using(using).filter(pk=thread["conversation_id"]).update(
            upvote_count=thread["upvotes"], downvote_count=thread["downvotes"]
        )


class Migration(migrations.Migration):

    dependencies = [("conversations", "0021_drop_unread_grant_tables")]

    operations = [migrations.RunPython(count_votes, migrations.RunPython.noop)]

"""Count the votes that threads already have.

Votes on threads were stored, but nothing counted them, so both numbers were 0. From now
on ``conversations/signals.py::recalculate_vote_counts`` counts them.
"""

from django.db import migrations
from django.db.models import Count, OuterRef, Subquery
from django.db.models.functions import Coalesce


def count_votes(apps, schema_editor):
    alias = schema_editor.connection.alias
    Conversation = apps.get_model("conversations", "Conversation")
    ConversationVote = apps.get_model("conversations", "ConversationVote")
    votes = ConversationVote._base_manager.using(alias)

    def number_of(vote_type):
        of_thread = votes.filter(conversation=OuterRef("pk"), vote_type=vote_type)
        numbers = of_thread.values("conversation").annotate(number=Count("pk"))
        return Coalesce(Subquery(numbers.values("number")), 0)

    # ``_base_manager`` also has the deleted threads, which can be restored.
    Conversation._base_manager.using(alias).filter(
        pk__in=votes.values("conversation")
    ).update(upvote_count=number_of("upvote"), downvote_count=number_of("downvote"))


class Migration(migrations.Migration):

    dependencies = [("conversations", "0021_drop_unread_grant_tables")]

    operations = [migrations.RunPython(count_votes, migrations.RunPython.noop)]

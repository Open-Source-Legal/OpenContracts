"""Leave out engagement numbers that count threads some readers cannot open.

They now count what every reader of the corpus can open, which leaves out some threads
that are about a document as well. The corpuses that have such threads show no numbers
until ``update_all_corpus_engagement_metrics`` has run. That also corrects the others,
where votes on deleted messages or what is behind an ethical wall may be counted.
"""

from django.db import migrations


def drop_former_counts(apps, schema_editor):
    alias = schema_editor.connection.alias
    Conversation = apps.get_model("conversations", "Conversation")
    CorpusEngagementMetrics = apps.get_model("corpuses", "CorpusEngagementMetrics")
    about_a_document = Conversation._base_manager.using(alias).filter(
        chat_with_corpus__isnull=False,
        chat_with_document__isnull=False,
        conversation_type="thread",
    )
    CorpusEngagementMetrics.objects.using(alias).filter(
        corpus__in=about_a_document.values("chat_with_corpus")
    ).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("corpuses", "0065_move_articles_to_their_path"),
        ("conversations", "0020_conversation_closed_to_creator"),
    ]

    operations = [migrations.RunPython(drop_former_counts, migrations.RunPython.noop)]

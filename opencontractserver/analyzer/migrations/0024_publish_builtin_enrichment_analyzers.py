from django.db import migrations

# Rows with these ids exist only where a user's request created the analyzer
# before the startup sync did, and that code left them private to that user.
BUILTIN_ANALYZER_IDS = ["corpus-reference-enrichment", "bounded-authority-crawl"]


def publish(apps, schema_editor):
    """Starting an analysis now takes READ on the analyzer."""
    Analyzer = apps.get_model("analyzer", "Analyzer")
    Analyzer.objects.filter(pk__in=BUILTIN_ANALYZER_IDS, is_public=False).update(
        is_public=True
    )


class Migration(migrations.Migration):

    dependencies = [("analyzer", "0023_source_permission_hot_path_indexes")]

    operations = [migrations.RunPython(publish, migrations.RunPython.noop)]

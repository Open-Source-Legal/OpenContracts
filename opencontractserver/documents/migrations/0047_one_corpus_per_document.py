"""Enforce corpus isolation without rewriting or deleting legacy data."""

from django.contrib.postgres.constraints import ExclusionConstraint
from django.db import migrations
from django.db.models import Count


def check_isolation(apps, schema_editor):
    paths = apps.get_model("documents", "DocumentPath")._base_manager
    conflicts = (
        paths.using(schema_editor.connection.alias)
        .values("document_id")
        .annotate(corpuses=Count("corpus_id", distinct=True))
        .filter(corpuses__gt=1)
    )
    if conflicts.exists():
        raise RuntimeError(
            "Some document records belong to multiple corpuses. Run "
            "manage.py check_document_isolation and resolve conflicts before retrying."
        )


class Migration(migrations.Migration):
    dependencies = [("documents", "0046_ingestion_run_policy")]
    operations = [
        migrations.RunPython(check_isolation, migrations.RunPython.noop),
        # Do not drop an extension shared with other indexes on rollback.
        migrations.RunSQL(
            "CREATE EXTENSION IF NOT EXISTS btree_gist", migrations.RunSQL.noop
        ),
        migrations.AddConstraint(
            model_name="documentpath",
            constraint=ExclusionConstraint(
                name="one_corpus_per_document",
                expressions=[("document", "="), ("corpus", "<>")],
            ),
        ),
    ]

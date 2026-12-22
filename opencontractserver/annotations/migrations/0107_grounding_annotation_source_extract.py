"""Attribute extraction evidence to the extract it supports.

Evidence rows get ``created_by_extract``, so they have the audience of their
extract and are deleted with it.

Existing rows are attributed when cells of exactly one extract cite them and
nothing else refers to them. A row that several extracts share, or that a chat,
report, note or relationship uses, stays as it is.

Going back keeps the attribution: the release before reads the field too.
"""

import django.db.models.deletion
from django.db import migrations, models
from django.db.models import Count, Min, OuterRef, Subquery


def attribute_evidence(apps, schema_editor):
    from opencontractserver.utils.extraction_grounding import without_references

    Annotation = apps.get_model("annotations", "Annotation")
    Datacell = apps.get_model("extracts", "Datacell")
    only_extract = (
        Datacell.objects.filter(sources=OuterRef("pk"))
        .order_by()
        .values("sources")
        .annotate(extracts=Count("extract", distinct=True), only=Min("extract"))
        .filter(extracts=1)
        .values("only")
    )
    without_references(
        Annotation.objects.filter(
            is_grounding_source=True,
            created_by_analysis__isnull=True,
            created_by_extract__isnull=True,
        ),
        "referencing_cell",
    ).update(created_by_extract=Subquery(only_extract))


class Migration(migrations.Migration):
    dependencies = [
        ("annotations", "0106_annotation_version_decision"),
        ("extracts", "0030_source_permission_hot_path_indexes"),
    ]

    operations = [
        migrations.AlterField(
            model_name="annotation",
            name="created_by_extract",
            field=models.ForeignKey(
                blank=True,
                help_text="If set, this annotation is private to the extract that created it",
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="created_annotations",
                to="extracts.extract",
            ),
        ),
        migrations.RunPython(attribute_evidence, migrations.RunPython.noop),
    ]

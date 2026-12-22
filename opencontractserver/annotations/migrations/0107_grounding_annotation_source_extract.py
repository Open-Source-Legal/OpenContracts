"""Attribute extraction evidence to the extract it supports.

Evidence rows get ``created_by_extract``, so they have the audience of their
extract and are deleted with it. The two partial unique constraints that back
``opencontractserver/utils/extraction_grounding.py`` gain the same column.

Existing rows are attributed when cells of exactly one extract cite them. A row
that several extracts share stays as it is.
"""

import django.db.models.deletion
from django.db import migrations, models
from django.db.models import Count, Min, OuterRef, Q, Subquery


def attribute_evidence(apps, schema_editor):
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
    Annotation.objects.filter(
        is_grounding_source=True,
        created_by_analysis__isnull=True,
        created_by_extract__isnull=True,
    ).update(created_by_extract=Subquery(only_extract))
    # Check the new foreign keys now: the constraints below are added in the same
    # transaction, and PostgreSQL refuses that while such checks are pending.
    schema_editor.execute("SET CONSTRAINTS ALL IMMEDIATE")


def constraint(kind, *identity):
    return models.UniqueConstraint(
        fields=[
            "document",
            "corpus",
            "annotation_label",
            *identity,
            "creator",
            "created_by_extract",
        ],
        condition=Q(
            structural=False, annotation_type=f"{kind}_LABEL", is_grounding_source=True
        ),
        nulls_distinct=False,
        name=f"annotation_unique_{kind.lower()}_label_grounding_key",
    )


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
        migrations.RemoveConstraint(
            model_name="annotation",
            name="annotation_unique_token_label_grounding_key",
        ),
        migrations.RemoveConstraint(
            model_name="annotation",
            name="annotation_unique_span_label_grounding_key",
        ),
        migrations.RunPython(attribute_evidence, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="annotation",
            constraint=constraint("TOKEN", "page", "raw_text"),
        ),
        migrations.AddConstraint(
            model_name="annotation",
            constraint=constraint("SPAN", "raw_text", "json"),
        ),
    ]

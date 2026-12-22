"""Let two extracts cite the same passage.

The two partial unique constraints that back
``opencontractserver/utils/extraction_grounding.py`` gain the source extract.
The new ones have their own names, so that they can be built before the old ones
are dropped: a build blocks writes to the table, a drop also blocks reads. Each
step commits on its own, because taking the second lock while holding the first
deadlocks with waiting writers. If a build is interrupted, drop the new indexes
that were finished before trying again.

NULLs count as equal in the new constraints. Rows of deleted corpuses can then
be duplicates, and going back makes duplicates of the rows that two extracts
have for one passage. All but the oldest lose ``is_grounding_source``, which
takes them out of the constraint. No row is deleted.
"""

from django.db import migrations, models
from django.db.models import Q, Window
from django.db.models.functions import RowNumber

IDENTITY = {"TOKEN": ["page", "raw_text"], "SPAN": ["raw_text", "json"]}


def key(kind):
    return ["document", "corpus", "annotation_label", *IDENTITY[kind], "creator"]


def evidence(kind):
    return Q(
        structural=False, annotation_type=f"{kind}_LABEL", is_grounding_source=True
    )


def unflag_duplicates(*extra_fields):
    def run(apps, schema_editor):
        Annotation = apps.get_model("annotations", "Annotation")
        for kind in IDENTITY:
            position = Window(
                RowNumber(), partition_by=[*key(kind), *extra_fields], order_by="pk"
            )
            duplicates = (
                Annotation.objects.filter(evidence(kind))
                .annotate(position=position)
                .filter(position__gt=1)
            )
            Annotation.objects.filter(pk__in=duplicates.values("pk")).update(
                is_grounding_source=False
            )

    return run


def add_constraint(kind):
    return migrations.AddConstraint(
        model_name="annotation",
        constraint=models.UniqueConstraint(
            fields=[*key(kind), "created_by_extract"],
            condition=evidence(kind),
            nulls_distinct=False,
            name=f"annotation_unique_{kind.lower()}_label_evidence_key",
        ),
    )


def remove_constraint(kind):
    return migrations.RemoveConstraint(
        model_name="annotation",
        name=f"annotation_unique_{kind.lower()}_label_grounding_key",
    )


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("annotations", "0107_grounding_annotation_source_extract")]

    operations = [
        migrations.RunPython(
            unflag_duplicates("created_by_extract"),
            migrations.RunPython.noop,
            atomic=True,
        ),
        add_constraint("TOKEN"),
        add_constraint("SPAN"),
        remove_constraint("TOKEN"),
        remove_constraint("SPAN"),
        # Backwards this runs first, before the old constraints return.
        migrations.RunPython(
            migrations.RunPython.noop, unflag_duplicates(), atomic=True
        ),
    ]

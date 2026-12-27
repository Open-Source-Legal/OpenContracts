"""Give metadata a cell of its own where it was saved into the cell of an extract.

An extract can run on the metadata schema of a corpus. ``setMetadataValue`` then
overwrote the cell of the extract. Metadata is now read and changed only in cells
without an extract (``MetadataService.values``), so a value saved that way gets one.
The cell of the extract stays as it is.

Reversing removes nothing, because a copy looks the same as a value typed since.
"""

from django.db import migrations


def copy_metadata(apps, schema_editor):
    Datacell = apps.get_model("extracts", "Datacell")
    alias = schema_editor.connection.alias
    # Extraction saves its result as ``data``, a person as ``value``.
    typed = Datacell.objects.using(alias).filter(
        extract__isnull=False,
        column__is_manual_entry=True,
        column__fieldset__corpus__isnull=False,
        data__has_key="value",
    )
    # If several extracts have one, the latest value wins.
    for cell in typed.order_by("-completed", "-pk"):
        Datacell.objects.using(alias).get_or_create(
            document_id=cell.document_id,
            column_id=cell.column_id,
            extract=None,
            defaults={
                "data": {"value": cell.data["value"]},
                "data_definition": cell.data_definition,
                "creator_id": cell.creator_id,
                "completed": cell.completed,
            },
        )


class Migration(migrations.Migration):
    dependencies = [("extracts", "0031_drop_duplicate_indexes")]

    operations = [migrations.RunPython(copy_metadata, migrations.RunPython.noop)]

"""Drop the grant tables of annotations and notes.

No access rule reads them, and nothing has been written there since 4.0.0.

Reversing makes the tables again, empty. Release 4.0.0 needs them: without them it can
delete neither such a row nor a user. See "Rolling back" in
``docs/permissioning/django_walls.md``.
"""

from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [("annotations", "0112_link_label_sets_made_for_a_corpus")]

    operations = [
        migrations.DeleteModel(name="AnnotationUserObjectPermission"),
        migrations.DeleteModel(name="AnnotationGroupObjectPermission"),
        migrations.DeleteModel(name="NoteUserObjectPermission"),
        migrations.DeleteModel(name="NoteGroupObjectPermission"),
    ]

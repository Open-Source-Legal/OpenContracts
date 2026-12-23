"""Link the label sets that uploads created for a corpus without one.

Such a set belonged to whoever made the first upload, which kept the owner of the
corpus from using it. Sets that another corpus uses as well stay as they are.
"""

from django.db import migrations
from django.db.models import Count, Min


def link(apps, schema_editor):
    LabelSet = apps.get_model("annotations", "LabelSet")
    made_by_uploads = LabelSet.objects.filter(
        title__regex=r"^Corpus [0-9]+ Set$",
        description="Auto-created label set",
        is_default=False,
        corpus__isnull=True,
    )
    used_once = made_by_uploads.annotate(
        uses=Count("used_by_corpus"), used_by=Min("used_by_corpus")
    ).filter(uses=1)
    for label_set_id, title, corpus_id in list(
        used_once.values_list("pk", "title", "used_by")
    ):
        if title == f"Corpus {corpus_id} Set":
            LabelSet.objects.filter(pk=label_set_id).update(corpus_id=corpus_id)


class Migration(migrations.Migration):
    dependencies = [("annotations", "0110_labelset_corpus")]

    operations = [migrations.RunPython(link, migrations.RunPython.noop)]

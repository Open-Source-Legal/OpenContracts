"""Move the article of a corpus to the path that tells it apart.

The article editor saved it like any other upload, and it was found by its title. A corpus
that has nothing at the path of the article keeps the front page that it shows now: of the
documents at its root with that title, the one that was added first.

A corpus with a document at that path shows it already. What was saved in the editor since
then stays an ordinary document titled Readme.CAML.
"""

from django.db import migrations
from django.db.models import Exists, OuterRef

ARTICLE = "Readme.CAML"
FORMER_PATHS = (f"/documents/{ARTICLE}", f"/{ARTICLE}")


def move_articles(apps, schema_editor):
    alias = schema_editor.connection.alias
    Corpus = apps.get_model("corpuses", "Corpus")
    DocumentPath = apps.get_model("documents", "DocumentPath")
    live = DocumentPath.objects.using(alias).filter(is_current=True, is_deleted=False)
    taken = live.filter(corpus=OuterRef("corpus"), path=ARTICLE)
    articles = live.filter(
        ~Exists(taken),
        path__in=FORMER_PATHS,
        folder=None,
        document__title=ARTICLE,
        document__file_type="text/markdown",
    )
    moved = set()
    for pk, corpus, document in list(
        articles.order_by("document_id").values_list("pk", "corpus_id", "document_id")
    ):
        if corpus in moved:
            continue
        moved.add(corpus)
        live.filter(pk=pk).update(path=ARTICLE)
        Corpus.objects.using(alias).filter(pk=corpus).update(
            readme_caml_document_id=document
        )


class Migration(migrations.Migration):

    dependencies = [
        ("corpuses", "0064_finish_guardian_upgrade"),
        ("documents", "0048_drop_duplicate_indexes"),
    ]

    operations = [migrations.RunPython(move_articles, migrations.RunPython.noop)]

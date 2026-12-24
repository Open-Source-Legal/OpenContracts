"""Show parser output in every copy of a document.

A ``StructuralAnnotationSet`` is shared by all copies of a document, but its
rows still named the corpus of the first upload, so a fork did not show them.
They no longer name a corpus (``opencontractserver/utils/structural_sets.py``).

Uploads of the same bytes used to put their rows in one set, where only the
corpus told them apart. Each of those parses first moves to a set of its own,
with the documents of its corpus, so that no document shows a passage twice.
Rows keep their ids and vectors. Repeated uploads into one corpus cannot be told
apart and stay as they are.

Each step commits on its own and can be repeated if it is interrupted.
"""

import uuid
from collections import Counter

from django.db import migrations, transaction
from django.db.models import Count, Min, Q

BATCH_SIZE = 5000


def separate_parses(apps, schema_editor):
    Annotation = apps.get_model("annotations", "Annotation")
    parsed = Annotation.objects.filter(structural_set__isnull=False)
    mixed = (
        parsed.values("structural_set")
        .annotate(
            corpora=Count("corpus", distinct=True),
            unbound=Count("pk", filter=Q(corpus__isnull=True)),
        )
        .filter(Q(corpora__gt=1) | Q(corpora=1, unbound__gt=0))
        .order_by("structural_set")
        .values_list("structural_set", flat=True)
    )
    for set_id in list(mixed):
        with transaction.atomic():
            separate_parses_in(apps, set_id)


def separate_parses_in(apps, set_id):
    Annotation = apps.get_model("annotations", "Annotation")
    Document = apps.get_model("documents", "Document")
    DocumentPath = apps.get_model("documents", "DocumentPath")
    rows = Annotation.objects.filter(structural_set=set_id).order_by()

    def passages(corpus_id):
        return Counter(rows.filter(corpus=corpus_id).values_list("page", "raw_text"))

    # Every copy already shows rows without a corpus, so they stay in this set.
    # A parse that does not repeat them all has to stay with them.
    unbound = passages(None)
    corpora = list(
        rows.filter(corpus__isnull=False)
        .values("corpus")
        .annotate(first=Min("pk"))
        .order_by("first")
        .values_list("corpus", flat=True)
    )
    for corpus_id in corpora if unbound else corpora[1:]:
        if unbound - passages(corpus_id):
            continue
        elsewhere = DocumentPath.objects.filter(
            is_current=True, is_deleted=False
        ).exclude(corpus=corpus_id)
        documents = Document.objects.filter(
            structural_annotation_set=set_id, path_records__corpus=corpus_id
        ).exclude(pk__in=elsewhere.values("document"))
        move_parse(apps, set_id, rows.filter(corpus=corpus_id), documents)


def move_parse(apps, set_id, rows, documents):
    Set = apps.get_model("annotations", "StructuralAnnotationSet")
    Relationship = apps.get_model("annotations", "Relationship")
    Document = apps.get_model("documents", "Document")

    copy = Set.objects.get(pk=set_id)
    copy.pk = None
    copy._state.adding = True
    copy.content_hash = f"{copy.content_hash[:119]}_{uuid.uuid4().hex[:8]}"
    documents = list(documents.order_by("pk"))
    if documents:
        copy.pawls_parse_file = documents[0].pawls_parse_file
        copy.txt_extract_file = documents[0].txt_extract_file
    copy.save()

    Document.objects.filter(pk__in=[document.pk for document in documents]).update(
        structural_annotation_set=copy
    )
    # Subtree groups never named a corpus. They follow the passages they join.
    Relationship.objects.filter(
        pk__in=Relationship.objects.filter(
            structural_set=set_id, source_annotations__in=rows
        ).values("pk")
    ).update(structural_set=copy)
    rows.update(structural_set=copy)


def clear_corpus(apps, schema_editor):
    for name in ("Annotation", "Relationship"):
        parsed = apps.get_model("annotations", name).objects.filter(
            structural_set__isnull=False, corpus__isnull=False
        )
        last = 0
        while True:
            batch = parsed.filter(pk__gt=last).order_by("pk")
            ids = list(batch.values_list("pk", flat=True)[:BATCH_SIZE])
            if not ids:
                break
            parsed.filter(pk__gt=last, pk__lte=ids[-1]).update(corpus=None)
            last = ids[-1]


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("annotations", "0109_drop_duplicate_indexes"),
        ("documents", "0026_add_structural_annotation_set"),
    ]

    operations = [
        migrations.RunPython(separate_parses, migrations.RunPython.noop),
        migrations.RunPython(clear_corpus, migrations.RunPython.noop),
    ]

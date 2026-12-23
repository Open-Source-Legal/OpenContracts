"""Record what each report searched, so that access to it can follow its sources."""

import django.contrib.postgres.fields
from django.db import migrations, models


def record_past_searches(apps, schema_editor):
    """Work out from the citations which corpora an existing report drew on.

    What else a past group run searched was not kept, so only corpora it cited
    can be recorded. Reports from now on record every corpus.
    """
    Annotation = apps.get_model("annotations", "Annotation")
    Document = apps.get_model("documents", "Document")
    DocumentPath = apps.get_model("documents", "DocumentPath")
    ResearchReport = apps.get_model("research", "ResearchReport")

    reports = ResearchReport.objects.defer("content", "memory", "tool_call_log")
    for report in reports.iterator():
        # An unfinished report has its citations in the findings only.
        cited_ids = set(report.source_annotations.values_list("pk", flat=True))
        for finding in report.findings or []:
            cited_ids.update(finding.get("citations") or [])
        cited = Annotation.objects.filter(pk__in=cited_ids)
        cited_in = cited.exclude(corpus=None).values_list("corpus_id", flat=True)
        documents_in = DocumentPath.objects.filter(
            document_id__in=cited.exclude(document=None).values("document_id")
        ).values_list("corpus_id", flat=True)
        searched = {report.corpus_id, *cited_in, *documents_in}

        # A structural annotation belongs to a parse that copies of a file
        # share. The copy the run read is in its corpus, or else in its group.
        members = {report.corpus_id}
        if report.corpus_group is not None:
            members.update(report.corpus_group.corpora.values_list("pk", flat=True))
        copies = DocumentPath.objects.filter(
            corpus_id__in=members,
            is_current=True,
            is_deleted=False,
            document__structural_annotation_set__in=cited.exclude(
                structural_set=None
            ).values("structural_set_id"),
        ).values_list(
            "corpus_id", "document_id", "document__structural_annotation_set_id"
        )
        in_own_corpus = {parse for pk, _, parse in copies if pk == report.corpus_id}
        read = [
            (pk, document_id)
            for pk, document_id, parse in copies
            if pk == report.corpus_id or parse not in in_own_corpus
        ]

        report.searched_corpus_ids = sorted(searched.union(pk for pk, _ in read))
        report.save(update_fields=["searched_corpus_ids"])
        report.source_annotations.add(*cited.values_list("pk", flat=True))
        report.source_documents.add(
            *Document.objects.filter(
                pk__in={
                    *cited.exclude(document=None).values_list("document_id", flat=True),
                    *(document_id for _, document_id in read),
                }
            ).values_list("pk", flat=True)
        )


class Migration(migrations.Migration):

    dependencies = [
        ("annotations", "0109_drop_duplicate_indexes"),
        ("corpuses", "0063_drop_duplicate_indexes"),
        ("documents", "0048_drop_duplicate_indexes"),
        ("research", "0005_researchreport_corpus_group"),
    ]

    operations = [
        migrations.AddField(
            model_name="researchreport",
            name="searched_corpus_ids",
            field=django.contrib.postgres.fields.ArrayField(
                base_field=models.BigIntegerField(),
                blank=True,
                default=list,
                help_text="Every corpus the run has searched. Reading the report takes READ on all of them.",
                size=None,
            ),
        ),
        migrations.AlterField(
            model_name="researchreport",
            name="source_annotations",
            field=models.ManyToManyField(
                blank=True,
                help_text="Annotations cited in a finding or in the final report",
                related_name="cited_in_research_reports",
                to="annotations.annotation",
            ),
        ),
        migrations.AlterField(
            model_name="researchreport",
            name="source_documents",
            field=models.ManyToManyField(
                blank=True,
                help_text="Documents that the cited annotations belong to",
                related_name="cited_in_research_reports",
                to="documents.document",
            ),
        ),
        migrations.RunPython(record_past_searches, migrations.RunPython.noop),
    ]

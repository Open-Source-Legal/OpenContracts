"""Record what each report searched and cited, so that access can follow it."""

from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import GinIndex
from django.db import migrations, models
from django.db.models import Q


def _cited_ids(report):
    """Citations of the final text, and of findings, which quote as well."""
    ids = set(report.source_annotations.values_list("pk", flat=True))
    findings = report.findings if isinstance(report.findings, list) else []
    for finding in findings:
        citations = finding.get("citations") if isinstance(finding, dict) else None
        for cited in citations if isinstance(citations, list) else []:
            if str(cited).isdecimal():
                ids.add(int(cited))
    return ids


def _readable_corpuses(apps, user_id):
    Corpus = apps.get_model("corpuses", "Corpus")
    UserGrant = apps.get_model("corpuses", "CorpusUserObjectPermission")
    GroupGrant = apps.get_model("corpuses", "CorpusGroupObjectPermission")
    read = {"permission__codename": "read_corpus"}
    granted = UserGrant.objects.filter(user_id=user_id, **read)
    through_group = GroupGrant.objects.filter(group__user=user_id, **read)
    return Corpus.objects.filter(
        Q(creator_id=user_id)
        | Q(is_public=True)
        | Q(pk__in=granted.values("content_object_id"))
        | Q(pk__in=through_group.values("content_object_id"))
    )


def record_past_sources(apps, schema_editor):
    """Work out from the citations what an existing report drew on.

    What else a past group run searched was not kept, so only corpora it cited
    can be recorded. Reports from now on record every corpus.
    """
    Annotation = apps.get_model("annotations", "Annotation")
    DocumentPath = apps.get_model("documents", "DocumentPath")
    ResearchReport = apps.get_model("research", "ResearchReport")

    reports = ResearchReport.objects.defer("content", "memory", "tool_call_log")
    for report in reports.iterator():
        cited = Annotation.objects.filter(pk__in=_cited_ids(report))
        documents = set(cited.values_list("document_id", flat=True)) - {None}
        corpuses = {
            report.corpus_id,
            *cited.values_list("corpus_id", flat=True),
            *DocumentPath.objects.filter(document_id__in=documents).values_list(
                "corpus_id", flat=True
            ),
        } - {None}

        # A structural annotation belongs to a parse that copies of a file
        # share. The copy the run read is in its own corpus, or else in one of
        # its group that the creator could read. It may have been replaced or
        # trashed since, and the group changed, so then any copy can be it.
        members = {report.corpus_id}
        if report.corpus_group is not None:
            members.update(report.corpus_group.corpora.values_list("pk", flat=True))
        in_scope, elsewhere = {}, {}
        for parse, current, deleted, *copy in DocumentPath.objects.filter(
            document__structural_annotation_set__in=cited.exclude(
                structural_set=None
            ).values("structural_set_id"),
        ).values_list(
            "document__structural_annotation_set_id",
            "is_current",
            "is_deleted",
            "corpus_id",
            "document_id",
        ):
            live = current and not deleted and copy[0] in members
            copies = in_scope if live else elsewhere
            copies.setdefault(parse, []).append(copy)
        for found in {**elsewhere, **in_scope}.values():
            own = [copy for copy in found if copy[0] == report.corpus_id]
            if not own and len(found) > 1:
                readable = set(
                    _readable_corpuses(apps, report.creator_id)
                    .filter(pk__in=[corpus_id for corpus_id, _ in found])
                    .values_list("pk", flat=True)
                )
                own = [copy for copy in found if copy[0] in readable]
            for corpus_id, document_id in own or found:
                corpuses.add(corpus_id)
                documents.add(document_id)

        generated = cited.filter(structural=False).exclude(creator=report.creator_id)
        analyses = set(generated.values_list("created_by_analysis_id", flat=True))
        extracts = set(generated.values_list("created_by_extract_id", flat=True))
        report.searched_corpus_ids = sorted(corpuses)
        report.cited_document_ids = sorted(documents)
        report.cited_analysis_ids = sorted(analyses - {None})
        report.cited_extract_ids = sorted(extracts - {None})
        report.save(
            update_fields=[
                "searched_corpus_ids",
                "cited_document_ids",
                "cited_analysis_ids",
                "cited_extract_ids",
            ]
        )


def _ids():
    return ArrayField(base_field=models.BigIntegerField(), blank=True, default=list)


class Migration(migrations.Migration):

    dependencies = [
        ("annotations", "0109_drop_duplicate_indexes"),
        ("corpuses", "0063_drop_duplicate_indexes"),
        ("documents", "0048_drop_duplicate_indexes"),
        ("research", "0005_researchreport_corpus_group"),
    ]

    operations = [
        migrations.AddField("researchreport", "searched_corpus_ids", _ids()),
        migrations.AddField("researchreport", "cited_document_ids", _ids()),
        migrations.AddField("researchreport", "cited_analysis_ids", _ids()),
        migrations.AddField("researchreport", "cited_extract_ids", _ids()),
        migrations.AddField(
            model_name="researchreport",
            name="sources_withdrawn",
            field=models.BooleanField(
                default=False,
                help_text="A source was deleted while the creator could not read it, so the report stays closed.",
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
        migrations.AddIndex(
            model_name="researchreport",
            index=GinIndex(
                fields=["cited_document_ids"], name="research_cited_documents"
            ),
        ),
        migrations.RunPython(record_past_sources, migrations.RunPython.noop),
    ]

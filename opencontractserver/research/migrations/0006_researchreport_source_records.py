"""Record what each report searched and cited, so that access can follow it."""

from django.contrib.postgres.indexes import GinIndex
from django.db import migrations, models
from django.db.models import ExpressionWrapper, Q

from opencontractserver.shared.db_portability import ArrayField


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


def _copies_read(apps, report, cited):
    """The ``(corpus, document)`` pairs that cited structural passages came from.

    Such a passage belongs to a parse that all copies of a file share. A run reads
    the copy in its own corpus. Only a run over a group can have read another one,
    which may be in the trash, replaced or out of the group by now.
    """
    DocumentPath = apps.get_model("documents", "DocumentPath")
    group = report.corpus_group
    members = set(group.corpora.values_list("pk", flat=True)) if group else set()
    parses = {}
    for (
        parse,
        corpus_id,
        document_id,
        is_current,
        is_deleted,
    ) in DocumentPath.objects.filter(
        document__structural_annotation_set__in=cited.exclude(
            structural_set=None
        ).values("structural_set_id")
    ).values_list(
        "document__structural_annotation_set_id",
        "corpus_id",
        "document_id",
        "is_current",
        "is_deleted",
    ):
        live = is_current and not is_deleted
        parses.setdefault(parse, []).append((corpus_id, document_id, live))

    for copies in parses.values():
        own = [copy for copy in copies if copy[0] == report.corpus_id]
        found = [copy for copy in own if copy[2]] or own
        if (group or report.searched_group) and not any(live for *_, live in own):
            found = own + [copy for copy in copies if copy[2] and copy[0] in members]
            found = found or copies
            readable = set(
                _readable_corpuses(apps, report.creator_id)
                .filter(pk__in=[corpus_id for corpus_id, *_ in found])
                .values_list("pk", flat=True)
            )
            found = [copy for copy in found if copy[0] in readable] or found
        for corpus_id, document_id, _ in found:
            yield corpus_id, document_id


def record_past_sources(apps, schema_editor):
    """Work out from the citations what an existing report drew on.

    What else a past group run searched was not kept, so only corpora it cited
    can be recorded. Reports from now on record every corpus.
    """
    Annotation = apps.get_model("annotations", "Annotation")
    DocumentPath = apps.get_model("documents", "DocumentPath")
    ResearchReport = apps.get_model("research", "ResearchReport")

    group_search = Q(tool_call_log__contains=[{"tool": "search_across_group"}])
    reports = ResearchReport.objects.defer(
        "content", "memory", "tool_call_log"
    ).annotate(
        searched_group=ExpressionWrapper(
            group_search, output_field=models.BooleanField()
        )
    )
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

        for corpus_id, document_id in _copies_read(apps, report, cited):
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

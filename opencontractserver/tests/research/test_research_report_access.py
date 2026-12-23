"""A research report quotes its sources, so it closes when they do."""

import importlib
from typing import Any, ClassVar
from uuid import uuid4

from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from walls import barriers

from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import Annotation, StructuralAnnotationSet
from opencontractserver.conversations.models import ChatMessage, Conversation
from opencontractserver.corpuses.models import Corpus, CorpusGroup
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.extracts.models import Extract, Fieldset
from opencontractserver.research.models import ResearchReport
from opencontractserver.research.services.research_reports import (
    ResearchCancelled,
    ResearchEnded,
    ResearchReportService,
)
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.permissioning.test_ethical_walls import (
    EthicalWallCase,
    enforced,
)
from opencontractserver.types.enums import JobStatus
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

User = get_user_model()

REPORT = """
    query ($slug: String!) {
        researchReportBySlug(slug: $slug) {
            content
            fullSourceAnnotationList { rawText }
            fullSourceDocumentList { title }
        }
    }
"""

CANCEL = """
    mutation ($id: ID!) {
        cancelResearchReport(id: $id) { ok message obj { id } }
    }
"""


@enforced
class ReportAccessTests(EthicalWallCase):
    group: ClassVar[CorpusGroup]
    report: ClassVar[ResearchReport]
    group_report: ClassVar[ResearchReport]

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        cls.group = CorpusGroup.objects.create(title="Both", creator=cls.colleague)
        cls.group.corpora.add(cls.matter, cls.other_matter)
        cls.report = cls.run_report("One corpus", cls.annotation)
        cls.group_report = cls.run_report(
            "Two corpora", cls.annotation, corpus_group=cls.group
        )

    @classmethod
    def run_report(cls, title, *cited, finish=True, **fields) -> ResearchReport:
        """A report as the worker writes it, without the model in between."""
        report = ResearchReport.objects.create(
            title=title,
            prompt="?",
            corpus=cls.matter,
            creator=cls.colleague,
            status=JobStatus.RUNNING.value,
            **fields,
        )
        service = ResearchReportService
        service.searchable_corpus_ids(report)
        cited_ids = [annotation.pk for annotation in cited]
        service.append_finding(
            report, {"section": "S", "claim": "They pay.", "citations": cited_ids}
        )
        if finish:
            ids = ",".join(map(str, cited_ids))
            service.finalize(
                report,
                executive_summary="They pay.",
                markdown_body=f'They must indemnify. <cite ids="{ids}"/>',
                retrieved_annotation_ids=cited_ids,
            )
        return report

    @classmethod
    def make_annotation(cls, **fields) -> Annotation:
        fields.setdefault("document", cls.document)
        fields.setdefault("corpus", cls.matter)
        return Annotation.objects.create(
            page=1,
            json={"x": 1},
            annotation_label=cls.annotation.annotation_label,
            creator=cls.owner,
            **fields,
        )

    @classmethod
    def parsed_clause(cls, *copies) -> Annotation:
        """A passage found by the parser. It names no document or corpus."""
        parse = StructuralAnnotationSet.objects.create(
            content_hash="shared", creator=cls.owner
        )
        Document.objects.filter(pk__in=[copy.pk for copy in copies]).update(
            structural_annotation_set=parse
        )
        return cls.make_annotation(
            raw_text="force majeure",
            document=None,
            corpus=None,
            structural=True,
            structural_set=parse,
        )

    def open(self, user, report) -> Any:
        return execute_as(user, REPORT, slug=report.slug)["researchReportBySlug"]

    def revoke(self, *rows):
        for row in rows:
            set_permissions_for_obj_to_user(self.colleague, row, [])

    def assert_open(self, report, expected):
        for permission in (P.READ, P.UPDATE, P.DELETE):
            self.assert_reach(self.colleague, report, expected, permission)
        self.assertEqual(self.open(self.colleague, report) is not None, expected)

    def test_the_creator_reads_the_report_and_its_sources(self):
        data = self.open(self.colleague, self.report)
        self.assertEqual(data["fullSourceAnnotationList"], [{"rawText": "indemnify"}])
        self.assertEqual(
            data["fullSourceDocumentList"], [{"title": self.document.title}]
        )
        self.assert_open(self.group_report, True)

    def test_a_source_that_is_gone_is_no_longer_listed(self):
        """The report goes on quoting it, but not what has become of it since."""
        self.revoke(self.document)
        data = self.open(self.colleague, self.report)
        self.assertEqual(len(data["fullSourceDocumentList"]), 1)
        self.matter.remove_document(document=self.document, user=self.owner)
        data = self.open(self.colleague, self.report)
        self.assertEqual(data["fullSourceDocumentList"], [])
        self.assertEqual(data["fullSourceAnnotationList"], [])

    def test_nobody_else_reads_it(self):
        for user in (self.owner, self.stranger):
            self.assert_reach(user, self.report, False)

    def test_it_closes_with_its_corpus(self):
        self.revoke(self.matter)
        self.assert_open(self.report, False)
        self.assert_open(self.group_report, False)

    def test_a_group_report_closes_when_a_cited_corpus_does(self):
        self.revoke(self.other_matter, self.other_document)
        self.assert_open(self.group_report, False)
        self.assert_open(self.report, True)

    def test_the_corpus_alone_keeps_it_open(self):
        self.revoke(self.document, self.other_document)
        self.assert_open(self.report, True)
        self.assert_open(self.group_report, True)

    def test_trashing_a_source_does_not_close_it(self):
        self.revoke(self.document)
        self.matter.remove_document(document=self.document, user=self.owner)
        self.assert_open(self.report, True)

    def test_a_wall_around_the_corpus_or_a_source_closes_it(self):
        for walled in (self.matter, self.document):
            with self.subTest(walled=type(walled).__name__):
                wall = barriers.screen(
                    "Conflict", parties=[self.colleague], objects=[walled]
                )
                self.assert_open(self.report, False)
                wall.delete()
                self.assert_open(self.report, True)

    def test_a_wall_around_a_source_named_only_by_the_parser_closes_it(self):
        clause = self.parsed_clause(self.document)
        report = self.run_report("Parsed", clause)
        self.assertEqual(report.cited_document_ids, [self.document.pk])
        barriers.screen("Conflict", parties=[self.colleague], objects=[self.document])
        self.assert_open(report, False)

    def test_a_walled_copy_that_the_run_never_saw_does_not_close_it(self):
        source = Document.objects.create(title="Copy", creator=self.owner)
        copy, _, _ = self.matter.add_document(document=source, user=self.owner)
        clause = self.parsed_clause(self.document, copy)
        barriers.screen("Conflict", parties=[self.colleague], objects=[copy])
        report = self.run_report("Parsed", clause)
        self.assertEqual(report.cited_document_ids, [self.document.pk])
        self.assert_open(report, True)

    def test_a_group_report_closes_with_a_corpus_it_searched_but_did_not_cite(self):
        self.assertEqual(self.group_report.cited_document_ids, [self.document.pk])
        self.revoke(self.other_matter, self.other_document)
        self.assert_open(self.group_report, False)

    def test_deleting_a_searched_corpus_does_not_open_it_again(self):
        self.revoke(self.other_matter)
        self.other_matter.delete()
        self.assert_open(self.group_report, False)

    def test_purging_a_source_does_not_open_it_again(self):
        self.revoke(self.matter)
        self.annotation.delete()
        self.assert_open(self.report, False)

    def test_deleting_a_source_opens_no_report_and_closes_none(self):
        """It stays as it was for each creator, whatever kind of source it is."""
        for kind in ("document", "analysis", "extract", "corpus"):
            for closed in (True, False):
                with self.subTest(kind=kind, closed=closed):
                    source, report, close = getattr(self, f"cite_{kind}")()
                    self.assert_open(report, True)
                    if closed:
                        close()
                        self.assert_open(report, False)
                    source.delete()
                    self.assert_open(report, not closed)

    def test_a_source_the_creator_could_read_does_not_close_the_report(self):
        """The report is closed at that moment, but for another reason."""
        for kind in ("document", "analysis", "extract"):
            with self.subTest(kind=kind):
                source, report, _ = getattr(self, f"cite_{kind}")()
                wall = barriers.screen(
                    f"Not about the {kind}",
                    parties=[self.colleague],
                    objects=[self.other_document],
                )
                ResearchReport.objects.filter(pk=report.pk).update(
                    cited_document_ids=[
                        *report.cited_document_ids,
                        self.other_document.pk,
                    ]
                )
                self.assert_open(report, False)
                source.delete()
                wall.delete()
                self.assert_open(report, True)

    def cite_document(self):
        document = Document.objects.create(title="Loose", creator=self.owner)
        passage = self.make_annotation(raw_text="rent", document=document)
        report = self.run_report("Document", passage)
        return (
            document,
            report,
            lambda: barriers.screen(
                "Purged", parties=[self.colleague], objects=[document]
            ),
        )

    def cite_analysis(self):
        analysis = self.private_analysis()
        passage = self.make_annotation(
            raw_text="privileged", created_by_analysis=analysis
        )
        report = self.run_report("Analysis", passage)
        return analysis, report, lambda: self.revoke(analysis)

    def cite_extract(self):
        extract = Extract.objects.create(
            name="Terms",
            corpus=self.matter,
            creator=self.owner,
            fieldset=Fieldset.objects.create(name="F", creator=self.owner),
        )
        set_permissions_for_obj_to_user(self.colleague, extract, [P.READ])
        passage = self.make_annotation(raw_text="term", created_by_extract=extract)
        report = self.run_report("Extract", passage)
        return extract, report, lambda: self.revoke(extract)

    def cite_corpus(self):
        corpus = Corpus.objects.create(title="Third", creator=self.owner)
        set_permissions_for_obj_to_user(self.colleague, corpus, [P.READ])
        self.group.corpora.add(corpus)
        report = self.run_report("Group", self.annotation, corpus_group=self.group)
        return corpus, report, lambda: self.revoke(corpus)

    def test_a_resumed_run_does_not_open_a_closed_report(self):
        """A second worker starts with nothing retrieved, and may cite nothing."""
        report = self.run_report("Resumed", self.annotation, finish=False)
        barriers.screen("Conflict", parties=[self.colleague], objects=[self.document])
        resumed = ResearchReport.objects.get(pk=report.pk)
        with self.assertRaises(ResearchCancelled):
            ResearchReportService.finalize_once(
                resumed,
                executive_summary="They pay.",
                markdown_body="They must indemnify.",
                retrieved_annotation_ids=[],
            )
        report.refresh_from_db()
        self.assertEqual(report.content, "")
        self.assertIsNone(report.workspace_document)
        self.assert_open(report, False)

    def test_a_source_dropped_from_the_final_text_still_counts(self):
        """The findings keep quoting it."""
        report = self.run_report("Dropped", self.annotation, finish=False)
        self.assertTrue(
            ResearchReportService.finalize_once(
                report,
                executive_summary="Nothing.",
                markdown_body="Nothing to report.",
                retrieved_annotation_ids=[],
            )
        )
        self.assert_open(report, True)
        barriers.screen("Conflict", parties=[self.colleague], objects=[self.document])
        self.assert_open(report, False)

    def test_an_unfinished_report_closes_too(self):
        """Findings and notes quote the sources before there is a final text."""
        report = self.run_report(
            "Unfinished", self.annotation, finish=False, corpus_group=self.group
        )
        self.assert_open(report, True)
        self.revoke(self.other_matter)
        self.assert_open(report, False)

    def test_a_corpus_added_to_the_group_during_the_run_counts(self):
        report = self.run_report(
            "Growing", self.annotation, finish=False, corpus_group=self.group
        )
        late = Corpus.objects.create(title="Late", creator=self.colleague)
        self.group.corpora.add(late)
        self.assertIn(late.pk, ResearchReportService.searchable_corpus_ids(report))
        self.assert_open(report, True)
        Corpus.objects.filter(pk=late.pk).update(creator=self.owner)
        self.revoke(late)
        self.assert_open(report, False)

    def private_analysis(self) -> Analysis:
        analyzer = Analyzer.objects.create(
            id=uuid4().hex, description="", task_name=uuid4().hex, creator=self.owner
        )
        analysis = Analysis.objects.create(
            analyzer=analyzer, analyzed_corpus=self.matter, creator=self.owner
        )
        set_permissions_for_obj_to_user(self.colleague, analysis, [P.READ])
        return analysis

    def test_it_closes_with_a_private_analysis_it_cites(self):
        analysis = self.private_analysis()
        finding = self.make_annotation(
            raw_text="privileged", analysis=analysis, created_by_analysis=analysis
        )
        report = self.run_report("Private", finding)
        self.assert_open(report, True)
        self.revoke(analysis)
        self.assert_open(report, False)

    # -- stopping a run ------------------------------------------------------
    def test_a_run_stops_when_its_creator_loses_access(self):
        report = self.run_report("Running", self.annotation, finish=False)
        self.assertFalse(ResearchReportService.cancel_if_requested(report))
        self.revoke(self.matter)
        with self.assertRaises(ResearchCancelled):
            ResearchReportService.cancel_if_requested(report)

    def test_a_run_stops_when_its_creator_leaves(self):
        report = self.run_report("Running", self.annotation, finish=False)
        User.objects.filter(pk=self.colleague.pk).update(is_active=False)
        with self.assertRaises(ResearchCancelled):
            ResearchReportService.cancel_if_requested(report)

    def test_a_report_that_has_ended_does_not_change(self):
        """A second worker can still hold it, and may have been slower."""
        stale = ResearchReport.objects.get(pk=self.report.pk)
        stale.status = JobStatus.RUNNING.value
        before = ResearchReport.objects.values().get(pk=self.report.pk)
        third = Corpus.objects.create(title="Third", creator=self.colleague)
        self.group.corpora.add(third)
        stale.corpus_group = self.group

        self.assertFalse(ResearchReportService.mark_started(stale, resuming=True))
        self.assertFalse(ResearchReportService.mark_cancelled(stale, warning="Late"))
        self.assertFalse(ResearchReportService.mark_failed(stale, "Late"))
        self.assertIn(third.pk, ResearchReportService.searchable_corpus_ids(stale))
        with self.assertRaises(ResearchEnded):
            ResearchReportService.append_finding(stale, {"claim": "Late"})
        with self.assertRaises(ResearchEnded):
            ResearchReportService.cancel_if_requested(stale)
        self.assertEqual(ResearchReport.objects.values().get(pk=self.report.pk), before)

    def test_the_creator_can_cancel_a_run_they_can_no_longer_read(self):
        report = self.run_report("Running", self.annotation, finish=False)
        self.revoke(self.matter)
        global_id = to_global_id("ResearchReportType", report.pk)

        denied = execute_as(self.owner, CANCEL, id=global_id)["cancelResearchReport"]
        self.assertEqual(
            denied, {"ok": False, "message": "Research report not found.", "obj": None}
        )
        report.refresh_from_db()
        self.assertFalse(report.cancel_requested)

        done = execute_as(self.colleague, CANCEL, id=global_id)["cancelResearchReport"]
        self.assertEqual(
            done, {"ok": True, "message": "Cancel requested.", "obj": None}
        )
        report.refresh_from_db()
        self.assertTrue(report.cancel_requested)

    # -- reports written before searches were recorded -----------------------
    def record_past_sources(self):
        migration = importlib.import_module(
            "opencontractserver.research.migrations.0006_researchreport_source_records"
        )
        migration.record_past_sources(apps, None)

    def past_report(self, *cited, finished=True, **fields) -> ResearchReport:
        """A report as it was stored before: only ``finalize`` linked its sources."""
        ids = [annotation.pk for annotation in cited]
        report = ResearchReport.objects.create(
            title="Past",
            prompt="?",
            corpus=self.matter,
            creator=self.colleague,
            findings=[{"claim": "They pay.", "citations": ids}],
            **fields,
        )
        if finished:
            report.source_annotations.add(*cited)
        return report

    def test_the_migration_finds_the_corpora_a_past_report_cites(self):
        other = self.make_annotation(
            raw_text="rent", document=self.other_document, corpus=self.other_matter
        )
        both = [self.matter.pk, self.other_matter.pk]
        for finished in (True, False):
            for cited, expected in (
                ([self.annotation], [self.matter.pk]),
                ([self.annotation, other], both),
                ([], [self.matter.pk]),
            ):
                with self.subTest(finished=finished, cited=len(cited)):
                    report = self.past_report(
                        *cited, finished=finished, corpus_group=self.group
                    )
                    self.record_past_sources()
                    report.refresh_from_db()
                    self.assertEqual(report.searched_corpus_ids, expected)
                    self.assertCountEqual(
                        report.cited_document_ids, [a.document_id for a in cited]
                    )

    def test_the_migration_finds_the_copy_a_parsed_passage_came_from(self):
        """The copy in the report's own corpus, or else the one in its group."""
        for copies, corpus, document in (
            ([self.other_document], self.other_matter, self.other_document),
            ([self.document, self.other_document], self.matter, self.document),
        ):
            with self.subTest(corpus=corpus.title):
                StructuralAnnotationSet.objects.filter(content_hash="shared").update(
                    content_hash="earlier"
                )
                clause = self.parsed_clause(*copies)
                report = self.past_report(clause, corpus_group=self.group)
                self.record_past_sources()
                report.refresh_from_db()
                self.assertCountEqual(
                    report.searched_corpus_ids, {self.matter.pk, corpus.pk}
                )
                self.assertEqual(report.cited_document_ids, [document.pk])

    def test_the_migration_passes_over_a_copy_the_creator_could_not_read(self):
        """Several corpora of the group hold the file. The run read one of them."""
        third = Corpus.objects.create(title="Third", creator=self.owner)
        source = Document.objects.create(title="Copy", creator=self.owner)
        hidden, _, _ = third.add_document(document=source, user=self.owner)
        self.group.corpora.add(third)
        clause = self.parsed_clause(self.other_document, hidden)
        report = self.past_report(clause, corpus_group=self.group)
        self.record_past_sources()
        report.refresh_from_db()
        self.assertEqual(report.cited_document_ids, [self.other_document.pk])
        self.assert_open(report, True)

    def migrated(self, *cited, **fields) -> ResearchReport:
        report = self.past_report(*cited, **fields)
        self.record_past_sources()
        report.refresh_from_db()
        return report

    def test_the_migration_finds_a_parsed_copy_that_is_no_longer_there(self):
        """Trashed or replaced since, or its corpus was taken out of the group."""
        path = DocumentPath.objects.filter(document=self.other_document)
        clause = self.parsed_clause(self.other_document)
        searched = [{"tool": "search_across_group"}]
        for change, about in (
            ({"is_deleted": True}, {"corpus_group": self.group}),
            ({"is_current": False}, {"corpus_group": self.group}),
            ({"is_current": True}, {"tool_call_log": searched}),
        ):
            with self.subTest(change=change):
                path.update(**change)
                report = self.migrated(clause, **about)
                self.assertEqual(
                    report.searched_corpus_ids,
                    sorted([self.matter.pk, self.other_matter.pk]),
                )
                self.assertEqual(report.cited_document_ids, [self.other_document.pk])

    def test_the_migration_closes_no_report_over_a_copy_it_never_read(self):
        """The run read the copy in its own corpus. Others hold the same file."""
        hidden = Corpus.objects.create(title="Hidden", creator=self.owner)
        source = Document.objects.create(title="Copy", creator=self.owner)
        other, _, _ = hidden.add_document(document=source, user=self.owner)
        clause = self.parsed_clause(self.document, other)
        path = DocumentPath.objects.filter(document=self.document)

        path.update(is_deleted=True)
        self.group.corpora.add(hidden)
        for about in ({}, {"corpus_group": self.group}):
            with self.subTest(trashed=True, **about):
                report = self.migrated(clause, **about)
                self.assertEqual(report.searched_corpus_ids, [self.matter.pk])
                self.assertEqual(report.cited_document_ids, [self.document.pk])
                self.assert_open(report, True)

        path.delete()
        with self.subTest(purged=True):
            report = self.migrated(clause)
            self.assertEqual(report.searched_corpus_ids, [self.matter.pk])
            self.assertEqual(report.cited_document_ids, [])
            self.assert_open(report, True)

    def test_a_passage_of_a_file_that_was_added_again_is_listed(self):
        clause = self.parsed_clause(self.document)
        report = self.run_report("Again", clause)
        self.revoke(self.document)  # The corpus alone gives access.
        DocumentPath.objects.filter(document=self.document).delete()
        source = Document.objects.create(title="Copy", creator=self.owner)
        again, _, _ = self.matter.add_document(document=source, user=self.owner)
        Document.objects.filter(pk=again.pk).update(
            structural_annotation_set=clause.structural_set
        )
        annotations, _ = ResearchReportService.readable_sources(report, self.colleague)
        self.assertEqual(list(annotations), [clause])

    def test_the_migration_passes_over_malformed_findings(self):
        good = {"citations": [self.annotation.pk]}
        for findings in (
            [None, "x", good],
            [{"citations": 5}, {"citations": ["²", None]}, good],
            {"a": 1},
        ):
            with self.subTest(findings=findings):
                report = self.past_report()
                ResearchReport.objects.filter(pk=report.pk).update(findings=findings)
                self.record_past_sources()
                report.refresh_from_db()
                self.assertEqual(
                    report.cited_document_ids,
                    [self.document.pk] if isinstance(findings, list) else [],
                )

    def test_sources_are_listed_without_asking_about_every_corpus(self):
        reader = self.colleague
        report = self.run_report(
            "Wide", self.annotation, corpus_group=self.group, finish=False
        )

        def queries() -> tuple[int, int]:
            with CaptureQueriesContext(connection) as captured:
                for rows in ResearchReportService.readable_sources(report, reader):
                    list(rows)
            return len(captured), sum(len(query["sql"]) for query in captured)

        before = queries()
        report.searched_corpus_ids = [
            *report.searched_corpus_ids,
            *(
                Corpus.objects.create(title=f"C{i}", creator=self.owner).pk
                for i in range(5)
            ),
        ]
        count, size = queries()
        self.assertEqual(count, before[0])
        self.assertLess(size, before[1] + 200)

    def test_the_migration_records_private_sources(self):
        analysis = self.private_analysis()
        passage = self.make_annotation(raw_text="p", created_by_analysis=analysis)
        report = self.past_report(passage)
        self.record_past_sources()
        report.refresh_from_db()
        self.assertEqual(report.cited_analysis_ids, [analysis.pk])
        self.revoke(analysis)
        self.assert_open(report, False)

    def test_chats_saved_by_past_runs_are_hidden(self):
        chats = {}
        for title, first in (
            ("run", "Execute the research task described in your instructions."),
            ("own", "What does clause 4 say?"),
        ):
            chat = Conversation.objects.create(
                title=title, creator=self.colleague, chat_with_corpus=self.matter
            )
            for kind, content in (("HUMAN", first), ("LLM", "They must indemnify.")):
                ChatMessage.objects.create(
                    conversation=chat,
                    creator=self.colleague,
                    msg_type=kind,
                    content=content,
                )
            chats[title] = chat
        importlib.import_module(
            "opencontractserver.research.migrations.0007_hide_saved_run_chats"
        ).hide_saved_run_chats(apps, None)
        self.assert_reach(self.colleague, chats["run"], False)
        self.assert_reach(self.colleague, chats["own"], True)
        messages = ChatMessage.objects.visible_to_user(self.colleague)
        self.assertEqual(
            set(messages.values_list("conversation_id", flat=True)), {chats["own"].pk}
        )

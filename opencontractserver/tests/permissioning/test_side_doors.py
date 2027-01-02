"""Ways around a rule: what a readable row, a filter or a tool must not give away.

Every case has the person who is kept out and one who is let in.
"""

import base64
import json
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from importlib import import_module
from itertools import product
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

from celery.result import allow_join_result
from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.core.management import CommandError, call_command
from django.db import connection
from django.db.models import Model
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from walls import barriers

from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import (
    DOC_TYPE_LABEL,
    TOKEN_LABEL,
    Annotation,
    AnnotationLabel,
    LabelSet,
)
from opencontractserver.badges.models import Badge, UserBadge
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
)
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
    CorpusActionExecution,
)
from opencontractserver.corpuses.services import CorpusService
from opencontractserver.corpuses.services.import_destinations import (
    ImportDestinationService,
)
from opencontractserver.documents.models import Document
from opencontractserver.enrichment.authorities import (
    AuthorityCorpusBootstrapper,
    AuthoritySection,
    bootstrap_authority_corpus,
)
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.llms.tools.core_tools.annotations import (
    duplicate_annotations_with_label,
)
from opencontractserver.llms.tools.core_tools.extracts_and_analyzers import (
    list_recent_analyses,
    list_recent_extracts,
)
from opencontractserver.llms.tools.moderation_tools import (
    get_message_content,
    get_thread_context,
)
from opencontractserver.llms.tools.tool_factory import build_inject_params_for_context
from opencontractserver.llms.tools.tool_registry import ToolFunctionRegistry
from opencontractserver.mcp.resources import get_corpus_resource
from opencontractserver.mcp.tools import get_corpus_info
from opencontractserver.notifications.models import (
    Notification,
    NotificationTypeChoices,
)
from opencontractserver.tasks.export_tasks_v2 import build_corpus_v2_zip
from opencontractserver.tasks.extract_orchestrator_tasks import mark_extract_complete
from opencontractserver.tasks.import_tasks import import_document_to_corpus
from opencontractserver.tests.fixtures import SAMPLE_PDF_FILE_ONE_PATH
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.permissioning.test_private_names import NamesTestCase
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.etl import build_label_lookups
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)

METADATA = """
    query ($document: ID!, $corpus: ID!) {
        documentMetadataDatacells(documentId: $document, corpusId: $corpus) {
            correctedData data
        }
    }
"""
SET_METADATA = """
    mutation ($document: ID!, $corpus: ID!, $column: ID!, $value: GenericScalar!) {
        setMetadataValue(
            documentId: $document, corpusId: $corpus, columnId: $column, value: $value
        ) { ok message }
    }
"""
DELETE_METADATA = """
    mutation ($document: ID!, $corpus: ID!, $column: ID!) {
        deleteMetadataValue(
            documentId: $document, corpusId: $corpus, columnId: $column
        ) { ok message }
    }
"""


class PdfReplacementTests(NamesTestCase):
    def test_editing_a_document_cannot_exchange_its_file(self):
        """Its creator keeps the right to edit it after losing the corpus."""
        filed = self.file(self.corpus, "Memo", self.colleague, pdf_file="memo.pdf")
        query = """
            mutation ($id: String!, $title: String) {
                updateDocument(id: $id, title: $title%s) { ok message }
            }
        """
        with self.assertRaisesRegex(AssertionError, "Unknown argument 'pdfFile'"):
            execute_as(
                self.colleague,
                query % ', pdfFile: "JVBERi0xLjQK"',
                id=self.gid(filed),
                title="Changed",
            )
        result = execute_as(
            self.colleague, query % "", id=self.gid(filed), title="Changed"
        )
        self.assertTrue(result["updateDocument"]["ok"])
        filed.refresh_from_db()
        self.assertEqual((filed.title, filed.pdf_file.name), ("Changed", "memo.pdf"))


class ExtractCellTests(NamesTestCase):
    """``colleague`` edits the corpus and has no right on the owner's extract."""

    def setUp(self):
        grant(self.colleague, self.corpus, [P.READ, P.UPDATE, P.DELETE])
        grant(self.colleague, self.document, [P.READ])
        self.fieldset = Fieldset.objects.create(
            name="House schema", corpus=self.corpus, creator=self.owner
        )
        self.column = Column.objects.create(
            name="Counterparty",
            fieldset=self.fieldset,
            data_type="STRING",
            output_type="str",
            is_manual_entry=True,
            creator=self.owner,
        )
        self.extract = Extract.objects.create(
            name="Private run",
            corpus=self.corpus,
            fieldset=self.fieldset,
            creator=self.owner,
        )
        self.extract.documents.add(self.document)
        self.cell = Datacell.objects.create(
            extract=self.extract,
            column=self.column,
            document=self.document,
            data_definition="str",
            data={"data": "Falcon"},
            llm_call_log="Prompt: find the counterparty",
            stacktrace="Traceback: /srv/app",
            creator=self.owner,
        )
        self.ids = {
            "document": self.gid(self.document),
            "corpus": self.gid(self.corpus),
        }

    def test_metadata_leaves_the_cells_of_an_extract_alone(self):
        column = self.gid(self.column)
        self.assertEqual(
            execute_as(self.colleague, METADATA, **self.ids),
            {"documentMetadataDatacells": []},
        )
        written = execute_as(
            self.colleague, SET_METADATA, **self.ids, column=column, value="Acme"
        )
        self.assertTrue(written["setMetadataValue"]["ok"])
        (shown,) = execute_as(self.colleague, METADATA, **self.ids)[
            "documentMetadataDatacells"
        ]
        self.assertIn("Acme", str(shown))
        removed = execute_as(self.colleague, DELETE_METADATA, **self.ids, column=column)
        self.assertTrue(removed["deleteMetadataValue"]["ok"])
        again = execute_as(self.colleague, DELETE_METADATA, **self.ids, column=column)
        self.assertFalse(again["deleteMetadataValue"]["ok"])

        self.cell.refresh_from_db()
        self.assertEqual(self.cell.data, {"data": "Falcon"})
        self.assertEqual(self.cell.creator, self.owner)

    def test_a_visitor_sees_metadata_and_not_the_cells_of_an_extract(self):
        column = self.gid(self.column)
        self.cell.corrected_data = {"data": "Kestrel"}
        self.cell.save()
        Corpus.objects.filter(pk=self.corpus.pk).update(is_public=True)
        Document.objects.filter(pk=self.document.pk).update(is_public=True)
        visitor = AnonymousUser()

        def shown():
            return execute_as(visitor, METADATA, **self.ids)[
                "documentMetadataDatacells"
            ]

        self.assertEqual(shown(), [])
        execute_as(
            self.colleague, SET_METADATA, **self.ids, column=column, value="Acme"
        )
        self.assertEqual(len(shown()), 1)
        self.assertNotIn("Kestrel", str(shown()))

    def test_a_second_value_replaces_the_first(self):
        for value in ("Acme", "Bolt"):
            execute_as(
                self.colleague,
                SET_METADATA,
                **self.ids,
                column=self.gid(self.column),
                value=value,
            )
        values = Datacell.objects.filter(column=self.column, extract__isnull=True)
        self.assertEqual(values.get().data, {"value": "Bolt"})

    def test_a_field_that_an_extract_uses_stays(self):
        """Deleting it would delete the results, which the colleague cannot see."""
        query = """
            mutation ($column: ID!) {
                deleteMetadataColumn(columnId: $column) { ok message }
            }
        """

        def delete():
            shown = execute_as(self.colleague, query, column=self.gid(self.column))
            return shown["deleteMetadataColumn"]["ok"]

        self.assertFalse(delete())
        self.cell.refresh_from_db()
        self.extract.delete()
        self.assertTrue(delete())

    def test_metadata_in_the_cell_of_an_extract_gets_its_own(self):
        """Setting a value used to overwrite the cell of the extract."""
        other = Extract.objects.create(
            name="Later run",
            corpus=self.corpus,
            fieldset=self.fieldset,
            creator=self.owner,
        )
        for extract, value, hour in ((self.extract, "Acme", 1), (other, "Bolt", 2)):
            Datacell.objects.update_or_create(
                extract=extract,
                column=self.column,
                document=self.document,
                defaults={
                    "data": {"value": value},
                    "data_definition": "str",
                    "creator": self.colleague,
                    "completed": datetime(2026, 1, 1, hour, tzinfo=UTC),
                },
            )
        second = self.file(self.corpus, "Untouched", self.owner)
        Datacell.objects.create(
            extract=self.extract,
            column=self.column,
            document=second,
            data_definition="str",
            data={"data": "Falcon"},
            creator=self.owner,
        )
        migration = import_module(
            "opencontractserver.extracts.migrations"
            ".0032_metadata_out_of_extract_cells"
        )
        for _ in range(2):
            migration.copy_metadata(apps, SimpleNamespace(connection=connection))
            copy = Datacell.objects.get(extract=None)
            self.assertEqual(
                (copy.document, copy.data, copy.creator),
                (self.document, {"value": "Bolt"}, self.colleague),
            )
        self.assertEqual(Datacell.objects.filter(extract__isnull=False).count(), 3)

    def test_the_notice_of_an_extract_does_not_name_a_private_schema(self):
        """Whoever may edit the extract can choose one that its creator cannot open."""
        schema = Fieldset.objects.create(name="My schema", creator=self.colleague)
        self.extract.fieldset = schema
        self.extract.save()

        def named():
            Notification.objects.all().delete()
            mark_extract_complete(self.extract.pk)
            notice = Notification.objects.get(
                notification_type=NotificationTypeChoices.EXTRACT_COMPLETE
            )
            assert notice.data is not None
            return notice.data["extract_name"], notice.data["fieldset_name"]

        self.assertEqual(named(), ("Private run", None))
        grant(self.owner, schema, [P.READ])
        self.assertEqual(named(), ("Private run", "My schema"))

    def test_cell_logs_are_for_whoever_ran_the_extract(self):
        """The prompt repeats a schema that readers of the extract may not see."""
        admin = User.objects.create_superuser("site-admin")
        for user in (self.colleague, admin):
            for row in (self.corpus, self.document, self.extract):
                grant(user, row, [P.READ])
        query = """
            query ($id: ID!) {
                extract(id: $id) { fullDatacellList { data llmCallLog stacktrace } }
            }
        """
        logs = {
            "llmCallLog": self.cell.llm_call_log,
            "stacktrace": self.cell.stacktrace,
        }
        for user, shown in (
            (self.colleague, {"llmCallLog": None, "stacktrace": None}),
            (self.owner, logs),
            (admin, logs),
        ):
            with self.subTest(user=user.username):
                result = execute_as(user, query, id=self.gid(self.extract))
                self.assertEqual(
                    result["extract"]["fullDatacellList"],
                    [{"data": self.cell.data, **shown}],
                )

    def test_a_tool_does_not_name_the_schema_of_a_readable_extract(self):
        grant(self.colleague, self.extract, [P.READ])
        Fieldset.objects.filter(pk=self.fieldset.pk).update(corpus=None)

        def listed():
            (row,) = list_recent_extracts(
                corpus_id=self.corpus.pk, user_id=self.colleague.pk
            )
            return row["name"], row["fieldset_id"], row["fieldset_name"]

        self.assertEqual(listed(), ("Private run", None, None))
        grant(self.colleague, self.fieldset, [P.READ])
        self.assertEqual(listed(), ("Private run", self.fieldset.pk, "House schema"))


class PrivateAnalyzerTests(NamesTestCase):
    """``colleague`` can read the analysis, and later the analyzer behind it."""

    def setUp(self):
        self.analyzer = Analyzer.objects.create(
            id="task.falcon",
            task_name="tasks.falcon",
            description="Finds falcon clauses",
            creator=self.owner,
        )
        self.analysis = Analysis.objects.create(
            analyzer=self.analyzer, analyzed_corpus=self.corpus, creator=self.owner
        )
        for row in (self.corpus, self.analysis):
            grant(self.colleague, row, [P.READ])

    def check(self, seen):
        """``seen()`` tells whether the analyzer shows."""
        self.assertFalse(seen())
        grant(self.colleague, self.analyzer, [P.READ])
        self.assertTrue(seen())

    def test_filters_do_not_confirm_a_guess(self):
        for argument in (
            'searchText: "falcon"',
            'analyzer_TaskName_In: ["tasks.falcon"]',
        ):
            grant(self.colleague, self.analyzer, [])
            query = "{ analyses(%s) { edges { node { id } } } }" % argument
            with self.subTest(argument=argument):
                self.check(
                    lambda: execute_as(self.colleague, query)["analyses"]["edges"]
                )

    def test_a_filter_on_actions_does_not_confirm_one(self):
        schema = Fieldset.objects.create(name="House schema", creator=self.owner)
        elsewhere = Corpus.objects.create(title="Other", creator=self.owner)
        agent = AgentConfiguration.objects.create(
            name="House agent",
            system_instructions="Read the lease.",
            scope="CORPUS",
            corpus=elsewhere,
            creator=self.owner,
        )
        query = """
            query ($id: ID!) {
                corpus(id: $id) { actions(%s: "%s") { edges { node { name } } } }
            }
        """
        for argument, row, runs, opened_by in (
            ("analyzer_Id", self.analyzer, {"analyzer": self.analyzer}, self.analyzer),
            ("fieldset_Id", schema, {"fieldset": schema}, schema),
            (
                "agentConfig_Id",
                agent,
                {"agent_config": agent, "task_instructions": "Read it."},
                elsewhere,
            ),
        ):
            action = CorpusAction.objects.create(
                name="Nightly",
                corpus=self.corpus,
                trigger="add_document",
                creator=self.owner,
                **runs,
            )
            grant(self.colleague, action, [P.READ])

            def names(user):
                shown = execute_as(
                    user, query % (argument, row.pk), id=self.gid(self.corpus)
                )
                return [
                    edge["node"]["name"] for edge in shown["corpus"]["actions"]["edges"]
                ]

            with self.subTest(argument=argument):
                self.assertEqual(names(self.owner), ["Nightly"])
                self.assertEqual(names(self.colleague), [])
                grant(self.colleague, opened_by, [P.READ])
                self.assertEqual(names(self.colleague), ["Nightly"])

    def test_documents_of_a_run_that_the_reader_cannot_open(self):
        hidden = Document.objects.create(title="Hidden", creator=self.owner)
        schema = Fieldset.objects.create(name="House schema", creator=self.owner)
        extract = Extract.objects.create(
            name="Run", corpus=self.corpus, fieldset=schema, creator=self.owner
        )
        grant(self.colleague, extract, [P.READ])
        for documents in (extract.documents, self.analysis.analyzed_documents):
            documents.add(self.document, hidden)
        by_document = """
            query ($id: String!) {
                analyses(analyzedDocumentId: $id) { edges { node { id } } }
            }
        """

        def found(user, document):
            shown = execute_as(user, by_document, id=self.gid(document))
            return len(shown["analyses"]["edges"])

        with self.subTest("a filter does not confirm one"):
            self.assertEqual(found(self.owner, hidden), 1)
            self.assertEqual(found(self.colleague, hidden), 0)
            self.assertEqual(
                found(self.colleague, self.document), 1, "the corpus shows this one"
            )
            grant(self.colleague, hidden, [P.READ])
            self.assertEqual(found(self.colleague, hidden), 1)
            grant(self.colleague, hidden, [])
        for tool in (list_recent_extracts, list_recent_analyses):
            with self.subTest("a tool does not count one", tool=tool.__name__):
                grant(self.colleague, self.document, [P.READ])
                counts = [
                    tool(corpus_id=self.corpus.pk, user_id=user.pk)[0]["document_count"]
                    for user in (self.owner, self.colleague)
                ]
                self.assertEqual(counts, [2, 1])

    def test_no_task_name_is_no_filter(self):
        shown = execute_as(
            self.colleague, "{ analyses(analyzer_TaskName_In: []) { totalCount } }"
        )
        self.assertEqual(shown["analyses"]["totalCount"], 1)

    def test_a_corpus_lists_the_analyzers_that_its_reader_can_open(self):
        query = "query ($id: ID!) { corpus(id: $id) { appliedAnalyzerIds } }"
        self.check(
            lambda: "task.falcon"
            in execute_as(self.colleague, query, id=self.gid(self.corpus))["corpus"][
                "appliedAnalyzerIds"
            ]
        )

    def test_annotations_do_not_tell_which_analyzer_made_them(self):
        label = AnnotationLabel.objects.create(
            text="Clause", label_type=TOKEN_LABEL, creator=self.owner
        )
        for text, analysis in (("made", self.analysis), ("by hand", None)):
            self.document.doc_annotations.create(
                corpus=self.corpus,
                raw_text=text,
                annotation_label=label,
                analysis=analysis,
                creator=self.owner,
                page=1,
            )
        query = """
            query ($corpus: ID!, $analyzers: String!) {
                annotations(corpusId: $corpus, createdWithAnalyzerId: $analyzers) {
                    edges { node { rawText } }
                }
            }
        """
        gid = to_global_id("AnalyzerType", self.analyzer.pk)

        def texts(analyzers):
            rows = execute_as(
                self.colleague,
                query,
                corpus=self.gid(self.corpus),
                analyzers=analyzers,
            )
            return {row["node"]["rawText"] for row in rows["annotations"]["edges"]}

        both = f"{gid},~~MANUAL~~"
        self.assertEqual(texts(gid), set())
        self.assertEqual(texts(both), {"by hand"})
        grant(self.colleague, self.analyzer, [P.READ])
        self.assertEqual(texts(gid), {"made"})
        self.assertEqual(texts(both), {"made", "by hand"})

    def test_a_tool_does_not_name_the_analyzer_of_a_readable_analysis(self):
        def listed():
            (row,) = list_recent_analyses(
                corpus_id=self.corpus.pk, user_id=self.colleague.pk
            )
            self.assertEqual(row["id"], self.analysis.pk)
            return row["analyzer_id"], row["analyzer_description"]

        self.assertEqual(listed(), (None, None))
        grant(self.colleague, self.analyzer, [P.READ])
        self.assertEqual(listed(), ("task.falcon", "Finds falcon clauses"))


class ThreadContextTests(NamesTestCase):
    def test_a_thread_names_the_corpus_and_document_that_its_reader_can_open(self):
        thread = Conversation.objects.create(
            title="Rent",
            chat_with_corpus=self.corpus,
            chat_with_document=self.document,
            conversation_type=ConversationTypeChoices.THREAD,
            creator=self.owner,
        )
        for user_id in (None, self.colleague.pk):
            with self.assertRaisesMessage(ValueError, "does not exist"):
                get_thread_context(thread.pk, user_id)
        grant(self.colleague, thread, [P.READ])
        nothing = (None,) * 4
        everything = (self.corpus.pk, "Matter", self.document.pk, "Lease")

        def named(user_id):
            context = get_thread_context(thread.pk, user_id)
            self.assertEqual(context["title"], "Rent")
            return tuple(
                context[key]
                for key in (
                    "corpus_id",
                    "corpus_title",
                    "document_id",
                    "document_title",
                )
            )

        self.assertEqual(named(self.colleague.pk), nothing)
        self.assertEqual(named(self.owner.pk), everything)
        grant(self.colleague, self.document, [P.READ])
        self.assertEqual(named(self.colleague.pk), (None, None, *everything[2:]))
        grant(self.colleague, self.corpus, [P.READ])
        self.assertEqual(named(self.colleague.pk), everything)

    def test_a_message_names_the_thread_only_while_its_author_can_read_it(self):
        thread = Conversation.objects.create(
            title="Rent",
            chat_with_corpus=self.corpus,
            conversation_type=ConversationTypeChoices.THREAD,
            creator=self.owner,
        )
        message = ChatMessage.objects.create(
            conversation=thread, content="Hi", msg_type="HUMAN", creator=self.colleague
        )

        def named():
            shown = get_message_content(message.pk, self.colleague.pk)
            self.assertEqual(shown["content"], "Hi")
            return shown["thread_id"], shown["thread_title"]

        self.assertEqual(named(), (None, None))
        with self.assertRaisesMessage(ValueError, "does not exist"):
            get_message_content(message.pk)
        grant(self.colleague, self.corpus, [P.READ])
        grant(self.colleague, thread, [P.READ])
        self.assertEqual(named(), (thread.pk, "Rent"))

    def test_the_model_does_not_choose_the_reader(self):
        for name, user_id in product(
            ("get_thread_context", "get_message_content"), (self.colleague.pk, None)
        ):
            tool = ToolFunctionRegistry.get().to_core_tool(name)
            assert tool is not None
            with self.subTest(tool=name, user_id=user_id):
                self.assertEqual(
                    build_inject_params_for_context(tool, user_id=user_id),
                    {"user_id": user_id},
                )


class TracebackTests(NamesTestCase):
    """Tracebacks name files and hosts. A public document has readers everywhere."""

    TRACE = "File /srv/app/parser.py, host docling:8001"

    def check(self, readers, shown_to, admin_reads: list[Model]):
        admin = User.objects.create_superuser("site-admin")
        for row in admin_reads:
            grant(admin, row, [P.READ])
        for user in readers:
            with self.subTest(user=user.username):
                self.assertEqual(shown_to(user), "")
        for user in (self.owner, admin):
            with self.subTest(user=user.username):
                self.assertEqual(shown_to(user), self.TRACE)

    def test_of_a_document(self):
        Document.objects.filter(pk=self.document.pk).update(
            is_public=True, processing_error_traceback=self.TRACE
        )
        query = "query ($id: ID!) { document(id: $id) { processingErrorTraceback } }"
        self.check(
            [AnonymousUser(), self.colleague],
            lambda user: execute_as(user, query, id=self.gid(self.document))[
                "document"
            ]["processingErrorTraceback"],
            admin_reads=[],
        )

    def test_of_a_corpus_action(self):
        action = CorpusAction.objects.create(
            name="Nightly",
            corpus=self.corpus,
            fieldset=Fieldset.objects.create(name="House schema", creator=self.owner),
            trigger="add_document",
            creator=self.owner,
        )
        run = CorpusActionExecution.objects.create(
            corpus_action=action,
            corpus=self.corpus,
            document=self.document,
            trigger=action.trigger,
            action_type="fieldset",
            queued_at=timezone.now(),
            error_traceback=self.TRACE,
            creator=self.owner,
        )
        for row in (self.corpus, run):
            grant(self.colleague, row, [P.READ])
        query = """
            query ($id: ID) {
                corpusActionExecutions(corpusId: $id) {
                    edges { node { errorTraceback } }
                }
            }
        """

        def shown_to(user):
            shown = execute_as(user, query, id=self.gid(self.corpus))
            (edge,) = shown["corpusActionExecutions"]["edges"]
            return edge["node"]["errorTraceback"]

        self.check([self.colleague], shown_to, admin_reads=[self.corpus, run])


@override_settings(WALLS_ENFORCE_WALLS=True)
class PublicationNoticeTests(NamesTestCase):
    def test_a_notice_does_not_cross_a_wall(self):
        """A wall outlasts publication, also for whoever uploaded the document."""
        partner = User.objects.create_user("partner", slug="partner")
        people = (self.colleague, partner)
        filed = {
            person: self.file(self.corpus, f"By {person.slug}", person)
            for person in people
        }
        blind = self.file(self.corpus, "Blind", partner)
        barriers.screen("Conflict", [self.colleague], [self.corpus])
        barriers.screen("One document", [partner], [blind])
        Notification.objects.all().delete()

        self.corpus.refresh_from_db()
        self.corpus.is_public = True
        self.corpus.save()

        notices = Notification.objects.filter(
            notification_type=NotificationTypeChoices.DOCUMENT_PUBLICIZED
        )
        self.assertEqual(
            [(notice.recipient, notice.data["document_id"]) for notice in notices],
            [(partner, filed[partner].pk)],
        )
        for document in (*filed.values(), blind):
            document.refresh_from_db()
            self.assertTrue(document.is_public)


@override_settings(WALLS_ENFORCE_WALLS=True)
class ScreenedLabelTests(NamesTestCase):
    """A wall around one label of a set that ``colleague`` can otherwise use."""

    def setUp(self):
        self.labels = LabelSet.objects.create(title="Labels", creator=self.owner)
        self.open, self.screened = (
            AnnotationLabel.objects.create(
                text=text, label_type=TOKEN_LABEL, creator=self.owner
            )
            for text in ("Project Eagle", "Project Falcon")
        )
        self.labels.annotation_labels.add(self.open, self.screened)
        self.corpus.label_set = self.labels
        self.corpus.save()
        grant(self.colleague, self.corpus, [P.CRUD])
        grant(self.colleague, self.labels, [P.READ, P.UPDATE])
        barriers.screen("Conflict", [self.colleague], [self.screened])

    def search(self, user, term, create=False):
        query = """
            mutation ($corpus: String!, $term: String!, $create: Boolean) {
                smartLabelSearchOrCreate(
                    corpusId: $corpus, searchTerm: $term, labelType: "TOKEN_LABEL",
                    createIfNotFound: $create
                ) { ok message labels { text } labelCreated }
            }
        """
        result = execute_as(
            user, query, corpus=self.gid(self.corpus), term=term, create=create
        )["smartLabelSearchOrCreate"]
        return result, [label["text"] for label in result["labels"]]

    def test_lists_of_labels_leave_it_out(self):
        analyzer = Analyzer.objects.create(
            id="task.a", task_name="tasks.a", creator=self.owner, is_public=True
        )
        analyzer.annotation_labels.add(self.open, self.screened)
        of_set = (
            "query ($id: ID!) { labelset(id: $id) { allAnnotationLabels { text } } }"
        )
        of_analyzer = (
            "query ($id: ID!) { analyzer(id: $id) { fullLabelList { text } } }"
        )
        for label in (self.open, self.screened):
            self.document.doc_annotations.create(
                corpus=self.corpus, annotation_label=label, creator=self.owner, page=1
            )
        address = f"{self.owner.slug}/{self.corpus.slug}"

        surfaces = {
            "label set": lambda user: execute_as(
                user, of_set, id=self.gid(self.labels)
            )["labelset"]["allAnnotationLabels"],
            "analyzer": lambda user: execute_as(
                user, of_analyzer, id=self.gid(analyzer)
            )["analyzer"]["fullLabelList"],
            "MCP resource": lambda user: json.loads(get_corpus_resource(address, user))[
                "label_set"
            ]["labels"],
            "MCP tool": lambda user: get_corpus_info(
                str(self.corpus.slug), self.owner.slug, user=user
            )["label_set"]["labels"],
        }
        for name, listed in surfaces.items():
            with self.subTest(surface=name):
                self.assertCountEqual(
                    [row["text"] for row in listed(self.owner)],
                    ["Project Eagle", "Project Falcon"],
                )
                self.assertEqual(
                    [row["text"] for row in listed(self.colleague)], ["Project Eagle"]
                )

    def test_an_export_leaves_out_what_nothing_in_it_uses(self):
        def exported(user):
            lookups = build_label_lookups(self.corpus.pk, user=user)
            return {label["text"] for label in lookups["text_labels"].values()}

        self.assertEqual(exported(self.owner), {"Project Eagle", "Project Falcon"})
        self.assertEqual(exported(self.colleague), {"Project Eagle"})

    def test_an_export_keeps_a_closed_set_closed(self):
        """Without READ on the set, only what the exported rows carry goes along."""
        reader = User.objects.create_user("reader", slug="reader")
        grant(reader, self.corpus, [P.READ])
        self.document.doc_annotations.create(
            corpus=self.corpus, annotation_label=self.open, creator=self.owner, page=1
        )
        spare = AnnotationLabel.objects.create(
            text="Project Heron", label_type=TOKEN_LABEL, creator=self.owner
        )
        self.labels.annotation_labels.add(spare)

        def exported(user):
            with (
                build_corpus_v2_zip(self.corpus.pk, user) as file,
                zipfile.ZipFile(file) as archive,
            ):
                data = json.loads(archive.read("data.json"))
            return {label["text"] for label in data["text_labels"].values()}

        self.assertEqual(exported(reader), {"Project Eagle"})
        self.assertEqual(exported(self.colleague), {"Project Eagle", "Project Heron"})
        barriers.screen("Whole set", [self.colleague], [self.labels])
        self.assertEqual(exported(self.colleague), {"Project Eagle"})

    def test_a_filter_does_not_tell_which_closed_set_a_corpus_uses(self):
        reader = User.objects.create_user("reader", slug="reader")
        grant(reader, self.corpus, [P.READ])
        query = """
            query ($id: String!) {
                corpuses(usesLabelsetId: $id) { edges { node { title } } }
            }
        """

        def found(user):
            shown = execute_as(user, query, id=self.gid(self.labels))
            return [edge["node"]["title"] for edge in shown["corpuses"]["edges"]]

        self.assertEqual(found(self.colleague), ["Matter"])
        self.assertEqual(found(reader), [])

    def test_an_agent_cannot_use_it_by_name(self):
        """It answers as for a label that is not there and cannot be added."""
        annotation = self.document.doc_annotations.create(
            corpus=self.corpus,
            annotation_label=self.open,
            creator=self.colleague,
            page=1,
            raw_text="Rent",
            json={},
        )

        def use(user, text):
            duplicate_annotations_with_label(
                [annotation.pk], new_label_text=text, creator_id=user.pk
            )

        for rights in ([P.READ], [P.READ, P.UPDATE]):
            grant(self.colleague, self.labels, rights)
            with (
                self.subTest(rights=rights),
                self.assertRaisesMessage(ValueError, "does not have these labels"),
            ):
                use(self.colleague, "Project Falcon")
        use(self.colleague, "Project Eagle")
        use(self.owner, "Project Falcon")
        self.assertEqual(self.labels.annotation_labels.count(), 2)

        barriers.screen("Whole set", [self.colleague], [self.labels])
        with self.assertRaisesMessage(ValueError, "does not have these labels"):
            use(self.colleague, "Project Eagle")

    def test_an_import_cannot_use_it_by_name(self):
        """The name in the file is only a key. The text of the label counts."""

        def allowed(user, text):
            labels = {"1": {"text": text, "label_type": TOKEN_LABEL}}
            data = {"text_labels": labels, "doc_labels": {}}
            return (
                ImportDestinationService.annotated_destination(
                    user, self.corpus.pk, data
                )
                is not None
            )

        self.assertFalse(allowed(self.colleague, "Project Falcon"))
        self.assertTrue(allowed(self.colleague, "Project Eagle"))
        self.assertTrue(allowed(self.owner, "Project Falcon"))
        grant(self.colleague, self.labels, [P.READ])
        self.assertTrue(allowed(self.colleague, "Project Eagle"))
        self.assertFalse(allowed(self.colleague, "Project Heron"), "a new label")

    def test_an_imported_document_cannot_use_it_without_defining_it(self):
        """A file may name labels of the corpus. This one is as good as unknown."""
        lease, secret = (
            AnnotationLabel.objects.create(
                text=text, label_type=DOC_TYPE_LABEL, creator=self.owner
            )
            for text in ("Lease", "Secret bid")
        )
        self.labels.annotation_labels.add(lease, secret)
        barriers.screen("Type of document", [self.colleague], [secret])
        pdf = base64.b64encode(SAMPLE_PDF_FILE_ONE_PATH.read_bytes()).decode()
        data = {
            "text_labels": {},
            "doc_labels": {},
            "pdf_name": "lease",
            "pdf_base64": pdf,
            "doc_data": {
                "title": "Lease",
                "content": "",
                "description": "",
                "page_count": 1,
                "pawls_file_content": [],
                "doc_labels": ["Lease", "Secret bid", "Never heard of"],
                "labelled_text": [],
            },
        }
        for user, used in (
            (self.owner, ["Lease", "Secret bid"]),
            (self.colleague, ["Lease"]),
        ):
            with self.subTest(user=user.username):
                document_id = import_document_to_corpus.run(
                    target_corpus_id=self.corpus.pk,
                    user_id=user.pk,
                    document_import_data=data,
                )
                rows = Annotation.objects.filter(document_id=document_id)
                self.assertEqual(
                    sorted(rows.values_list("annotation_label__text", flat=True)), used
                )

    def test_the_manifest_of_an_analyzer_leaves_it_out(self):
        names = [{"text": label.text} for label in (self.open, self.screened)]
        analyzer = Analyzer.objects.create(
            id="task.a",
            task_name="tasks.a",
            creator=self.owner,
            is_public=True,
            manifest={
                "metadata": {"id": "a"},
                "text_labels": names,
                "doc_labels": names,
            },
        )
        AnnotationLabel.objects.update(analyzer=analyzer)
        query = "query ($id: ID!) { analyzer(id: $id) { manifest } }"
        for user, shown in ((self.owner, names), (self.colleague, names[:1])):
            with self.subTest(user=user.username):
                self.assertEqual(
                    execute_as(user, query, id=self.gid(analyzer))["analyzer"][
                        "manifest"
                    ],
                    {
                        "metadata": {"id": "a"},
                        "text_labels": shown,
                        "doc_labels": shown,
                    },
                )

    def test_a_search_does_not_find_it(self):
        self.assertEqual(
            self.search(self.owner, "project")[1], ["Project Eagle", "Project Falcon"]
        )
        self.assertEqual(self.search(self.colleague, "project")[1], ["Project Eagle"])

    def test_creating_it_neither_shows_nor_doubles_it(self):
        result, shown = self.search(self.colleague, "Project Falcon", create=True)
        self.assertEqual((result["ok"], shown), (False, []))
        self.assertEqual(result["message"], "Label set not found or permission denied.")
        self.assertEqual(
            self.labels.annotation_labels.filter(text="Project Falcon").count(), 1
        )
        result, shown = self.search(self.colleague, "Falcon", create=True)
        self.assertEqual((result["labelCreated"], shown), (True, ["Falcon"]))

    def test_a_wall_around_the_set_closes_the_search(self):
        barriers.screen("Whole set", [self.colleague], [self.labels])
        self.assertEqual(self.search(self.colleague, "project")[1], [])


class CachedStatisticsTests(NamesTestCase):
    def test_cached_badges_are_checked_again(self):
        badge = Badge.objects.create(
            name="Closed Falcon",
            description="Deal",
            icon="Award",
            badge_type="CORPUS",
            corpus=self.corpus,
            creator=self.owner,
            is_public=True,
        )
        User.objects.update(is_profile_public=True)
        UserBadge.objects.create(user=self.owner, badge=badge, corpus=self.corpus)
        grant(self.colleague, self.corpus, [P.READ])
        cache.clear()
        self.addCleanup(cache.clear)

        def shown():
            stats = execute_as(
                self.colleague,
                "{ communityStats { badgeDistribution { badge { name } } } }",
            )["communityStats"]
            return [row["badge"]["name"] for row in stats["badgeDistribution"]]

        self.assertEqual(shown(), ["Closed Falcon"])
        self.assertEqual(shown(), ["Closed Falcon"], "from the cache")
        grant(self.colleague, self.corpus, [])
        self.assertEqual(shown(), [])


class AuthorityPublicationTests(NamesTestCase):
    """Publishing an authority corpus shows its label set to everyone."""

    SECTIONS = [AuthoritySection(key="zz:1", heading="Section 1", text="Rent is due.")]

    def setUp(self):
        self.labels = LabelSet.objects.create(title="House labels", creator=self.owner)
        grant(self.colleague, self.labels, [P.READ])
        self.authority = Corpus.objects.create(
            title="Authority", creator=self.colleague, label_set=self.labels
        )

    def publish(self):
        return bootstrap_authority_corpus(
            creator_id=self.colleague.pk,
            corpus_title="Authority",
            sections=self.SECTIONS,
            make_public=True,
            relink=False,
        )

    def state(self):
        self.authority.refresh_from_db()
        return self.authority.is_public, self.authority.document_count()

    def test_it_takes_the_rights_of_any_other_publication(self):
        self.assertFalse(
            CorpusService.set_visibility(self.colleague, self.authority, True).ok
        )
        with self.assertRaises(PermissionDenied):
            self.publish()
        self.assertEqual(self.state(), (False, 0), "nothing is written either")

        grant(self.colleague, self.labels, [P.READ, P.UPDATE])
        self.assertTrue(self.publish()["made_public"])
        self.assertEqual(self.state(), (True, 1))
        self.assertFalse(self.authority.backend_lock)
        self.labels.refresh_from_db()
        self.assertTrue(self.publish()["made_public"], "it is public already")

    def test_it_opens_the_texts_and_nothing_else(self):
        grant(self.colleague, self.labels, [P.READ, P.UPDATE])
        mine = {"creator": self.colleague}
        analyzer = Analyzer.objects.create(
            id="task.mine", task_name="tasks.mine", **mine
        )
        schema = Fieldset.objects.create(name="My schema", description="", **mine)
        kept = [
            analyzer,
            schema,
            Analysis.objects.create(
                analyzer=analyzer, analyzed_corpus=self.authority, **mine
            ),
            Extract.objects.create(
                name="My notes", corpus=self.authority, fieldset=schema, **mine
            ),
        ]
        self.publish()
        self.assertEqual(self.state(), (True, 1))
        for row in kept:
            with self.subTest(type(row).__name__):
                row.refresh_from_db()
                self.assertFalse(row.is_public)

    def test_a_job_that_works_on_the_corpus_does_not_stop_it(self):
        """Two crawls can fill the same authority at the same time."""
        grant(self.colleague, self.labels, [P.READ, P.UPDATE])
        self.assertTrue(CorpusService.claim_lock(self.authority.pk))
        self.publish()
        self.assertEqual(self.state(), (True, 1))
        self.assertTrue(self.authority.backend_lock, "the other job still holds it")

    def test_a_right_that_is_lost_meanwhile_keeps_it_private(self):
        grant(self.colleague, self.labels, [P.READ, P.UPDATE])
        write = AuthorityCorpusBootstrapper.bootstrap

        def write_and_lose(*args, **kwargs):
            result = write(*args, **kwargs)
            grant(self.colleague, self.labels, [P.READ])
            return result

        with (
            patch.object(AuthorityCorpusBootstrapper, "bootstrap", write_and_lose),
            self.assertRaises(PermissionDenied),
        ):
            self.publish()
        self.assertEqual(self.state(), (False, 1))

    def test_the_command_reports_a_refusal(self):
        with tempfile.TemporaryDirectory() as folder:
            spec = Path(folder) / "spec.json"
            section = {"key": "zz:1", "heading": "Section 1", "text": "Rent is due."}
            spec.write_text(json.dumps({"sections": [section]}))
            with self.assertRaisesMessage(CommandError, "label set"):
                call_command(
                    "bootstrap_authority",
                    creator=self.colleague.username,
                    title="Authority",
                    file=str(spec),
                    public=True,
                    no_relink=True,
                )
        self.assertEqual(self.state(), (False, 0))


class ConcurrentPublicationTests(TransactionTestCase):
    def test_two_crawls_can_publish_one_authority(self):
        crawler = User.objects.create_user("crawler")
        authority = Corpus.objects.create(title="Code", creator=crawler)
        both_wrote = Barrier(2, timeout=30)
        write = AuthorityCorpusBootstrapper.bootstrap

        def write_and_wait(*args, **kwargs):
            result = write(*args, **kwargs)
            both_wrote.wait()
            return result

        def crawl(number):
            try:
                section = AuthoritySection(
                    key=f"zz:{number}", heading=f"Section {number}", text="Rent is due."
                )
                return bootstrap_authority_corpus(
                    creator_id=crawler.pk,
                    corpus_title="Code",
                    sections=[section],
                    make_public=True,
                    relink=False,
                )["made_public"]
            finally:
                connection.close()

        # An eager task sets a Celery flag for the whole process and puts it back.
        # Two at once can leave it set, and later tests could not wait for a result.
        with (
            allow_join_result(),
            patch.object(AuthorityCorpusBootstrapper, "bootstrap", write_and_wait),
            ThreadPoolExecutor(2) as pool,
        ):
            self.assertEqual(list(pool.map(crawl, (1, 2))), [True, True])
        authority.refresh_from_db()
        self.assertEqual((authority.is_public, authority.backend_lock), (True, False))
        self.assertEqual(authority.document_count(), 2)

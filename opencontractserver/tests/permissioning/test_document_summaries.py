"""One rule for a document's summary, whichever way it is written."""

from concurrent.futures import ThreadPoolExecutor
from typing import Any
from unittest import skipUnless
from unittest.mock import MagicMock

from asgiref.sync import async_to_sync
from django.db import connection, transaction
from django.test import TransactionTestCase, override_settings
from walls import barriers

from opencontractserver.constants.tools import CORPUS_ENTRY_RIGHTS
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services.visibility import CorpusVisibilityService
from opencontractserver.documents.models import Document
from opencontractserver.documents.services import DocumentSummaryService
from opencontractserver.extracts.services import MetadataService
from opencontractserver.llms.agents.agent_factory import _usable_tools
from opencontractserver.llms.tools.pydantic_ai_tools import (
    PydanticAIDependencies,
    PydanticAIToolFactory,
)
from opencontractserver.llms.tools.tool_factory import build_inject_params_for_context
from opencontractserver.llms.tools.tool_registry import ToolFunctionRegistry
from opencontractserver.tests.helpers import execute_as, wait_for_a_blocked_query
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

UPDATE = """
    mutation ($document: ID!, $corpus: ID!, $text: String!) {
        updateDocumentSummary(documentId: $document, corpusId: $corpus, newContent: $text) {
            ok message version obj { id }
        }
    }
"""


class DocumentSummaryTests(TransactionTestCase):
    """``owner`` has the corpus and its document. ``member`` gets what a test needs."""

    def setUp(self):
        self.owner = User.objects.create_user(username="summary-owner")
        self.member = User.objects.create_user(username="summary-member")
        self.corpus = Corpus.objects.create(title="Deals", creator=self.owner)
        self.document, _, _ = self.corpus.add_document(
            document=Document.objects.create(title="Lease", creator=self.owner),
            user=self.owner,
        )
        self.versions = 0

    def grant(self, corpus, document):
        set_permissions_for_obj_to_user(self.member, self.corpus, corpus)
        set_permissions_for_obj_to_user(self.member, self.document, document)

    def tool(self, name="update_document_summary"):
        tool = ToolFunctionRegistry.get().to_core_tool(name)
        assert tool is not None
        return tool

    def through_graphql(self, user, text):
        result = execute_as(
            user,
            UPDATE,
            document=to_global_id("DocumentType", self.document.pk),
            corpus=to_global_id("CorpusType", self.corpus.pk),
            text=text,
        )["updateDocumentSummary"]
        self.assertEqual(result["obj"] is not None, result["ok"])
        return result["ok"]

    def through_agent(self, user, text, **context):
        """Call the approved tool as the agent of ``context`` would."""
        context = {"user_id": user.pk, "corpus_id": self.corpus.pk, **context}
        tool = PydanticAIToolFactory.create_tool(
            self.tool(),
            inject_params=build_inject_params_for_context(self.tool(), **context),
        )
        ctx: Any = MagicMock(
            deps=PydanticAIDependencies(**context, skip_approval_gate=True)
        )
        named = {} if "document_id" in context else {"document_id": self.document.pk}
        try:
            result = async_to_sync(tool)(ctx, new_content=text, **named)
        except PermissionError:
            return False
        return isinstance(result, dict) and result["created"]

    def through_document_agent(self, user, text):
        return self.through_agent(user, text, document_id=self.document.pk)

    def assert_may_write(self, user, expected):
        """Every way of writing gives the same answer, and leaves no trace of a refusal."""
        for write in (
            self.through_graphql,
            self.through_agent,
            self.through_document_agent,
        ):
            with self.subTest(write.__name__, user=user.username):
                text = f"Version {self.versions + 1} by {user.username}"
                self.assertEqual(write(user, text), expected)
                self.versions += expected
                revisions = self.document.summary_revisions.filter(corpus=self.corpus)
                self.assertEqual(revisions.count(), self.versions)
                if expected:
                    newest = revisions.latest("version")
                    self.assertEqual((newest.snapshot, newest.author), (text, user))
        for resource in (self.document, self.corpus):
            offered = async_to_sync(_usable_tools)(
                [self.tool()], user_id=user.pk, resource=resource, corpus=self.corpus
            )
            # An agent is opened by whoever reads both, so only the right to write
            # is asked here.
            may_update = self.corpus.user_can(user, P.UPDATE)
            self.assertEqual(bool(offered), may_update)

    def offered(self, user, resource):
        """Which of the tools for a document's entry in a corpus an agent gets."""
        tools = [self.tool(name) for name in CORPUS_ENTRY_RIGHTS]
        usable = async_to_sync(_usable_tools)(
            tools, user_id=user.pk, resource=resource, corpus=self.corpus
        )
        return {tool.name for tool in tools if tool in usable}

    def test_agents_offer_what_the_services_will_do(self):
        everything = set(CORPUS_ENTRY_RIGHTS)
        for corpus, expected in (
            ([P.READ], set()),
            ([P.READ, P.UPDATE], everything - {"delete_document"}),
            ([P.READ, P.DELETE], {"delete_document"}),
            ([P.READ, P.UPDATE, P.DELETE], everything),
        ):
            self.grant(corpus, [P.READ])
            for resource in (self.document, self.corpus):
                with self.subTest(corpus=corpus, resource=resource):
                    self.assertEqual(self.offered(self.member, resource), expected)

    def test_a_public_corpus_offers_nothing_that_needs_approval(self):
        """Also in an agent for a document that is not public itself."""
        self.assertFalse(self.document.is_public)
        self.assertEqual(
            self.offered(self.owner, self.document), set(CORPUS_ENTRY_RIGHTS)
        )
        self.corpus.is_public = True
        self.assertEqual(self.offered(self.owner, self.document), set())

    def test_simultaneous_revisions_are_numbered_one_after_the_other(self):
        ids = self.document.pk, self.corpus.pk

        def revise(number):
            try:
                return DocumentSummaryService.revise(self.owner, *ids, f"Text {number}")
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=4) as pool:
            changes = [result.value for result in pool.map(revise, range(12))]
        self.assertEqual(
            sorted(change.version for change in changes if change), list(range(1, 13))
        )

    @skipUnless(connection.vendor == "postgresql", "SQLite has no row locks")
    def test_a_revision_waits_for_a_publication(self):
        """Publishing locks the corpus and then its documents."""

        def revise():
            try:
                return DocumentSummaryService.revise(
                    self.owner, self.document.pk, self.corpus.pk, "Terms"
                )
            finally:
                connection.close()

        with ThreadPoolExecutor(1) as pool:
            with transaction.atomic():
                Corpus.objects.select_for_update().get(pk=self.corpus.pk)
                revision = pool.submit(revise)
                wait_for_a_blocked_query()
                CorpusVisibilityService.check_publication(self.corpus, lock=True)
                self.assertFalse(revision.done())
            self.assertTrue(revision.result(timeout=10).ok)

    def test_whoever_edits_the_corpus_can_revise_any_summary(self):
        self.assert_may_write(self.owner, True)
        self.grant([P.READ, P.UPDATE], [P.READ])
        self.assert_may_write(self.member, True)
        # The first author has no more say than anyone else, and no less.
        self.assert_may_write(self.owner, True)

    def test_reading_the_corpus_is_not_enough(self):
        for corpus, document in (
            ([P.READ], [P.READ]),
            # Every right to the document itself does not add one to the corpus.
            ([P.READ], [P.CRUD]),
            ([P.UPDATE], [P.CRUD]),
            ([], [P.CRUD]),
            ([], []),
        ):
            with self.subTest(corpus=corpus, document=document):
                self.grant(corpus, document)
                self.assert_may_write(self.member, False)

    def test_an_author_who_lost_the_corpus_stops_writing(self):
        self.grant([P.READ, P.UPDATE], [P.READ])
        self.assert_may_write(self.member, True)
        self.grant([P.READ], [P.READ])
        self.assert_may_write(self.member, False)

    def test_the_document_must_be_readable_itself(self):
        self.grant([P.READ, P.UPDATE], [])
        self.assertTrue(self.corpus.user_can(self.member, P.UPDATE))
        self.assert_may_write(self.member, False)

    def test_the_document_must_be_in_the_corpus(self):
        self.corpus.remove_document(document=self.document, user=self.owner)
        self.assert_may_write(self.owner, False)
        self.document = Document.objects.create(title="Loose", creator=self.owner)
        self.assert_may_write(self.owner, False)

    def test_a_visitor_writes_nothing_in_a_public_corpus(self):
        Corpus.objects.filter(pk=self.corpus.pk).update(is_public=True)
        Document.objects.filter(pk=self.document.pk).update(is_public=True)
        self.corpus.refresh_from_db()
        self.assert_may_write(self.member, False)

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_wall_around_the_document_or_the_corpus_stops_the_owner(self):
        for matter in (self.document, self.corpus):
            with self.subTest(matter):
                wall = barriers.screen("Conflict", [self.owner], [matter])
                self.assert_may_write(self.owner, False)
                wall.delete()
        self.assert_may_write(self.owner, True)

    def test_metadata_follows_the_same_rule(self):
        for corpus, document, expected in (
            ([P.READ, P.UPDATE], [P.READ], True),
            ([P.READ], [P.CRUD], False),
            ([P.READ, P.UPDATE], [], False),
            ([], [P.CRUD], False),
        ):
            with self.subTest(corpus=corpus, document=document):
                self.grant(corpus, document)
                ids = self.document.pk, self.corpus.pk
                self.assertEqual(
                    MetadataService.check_metadata_mutation_permission(
                        self.member, *ids
                    )[0],
                    expected,
                )
                self.assertEqual(
                    DocumentSummaryService.revise(self.member, *ids, "Text").ok,
                    expected,
                )

    def test_the_same_text_adds_no_version(self):
        ids = self.document.pk, self.corpus.pk
        for text, created, version in (
            ("", False, 0),
            ("Rent is 10", True, 1),
            ("Rent is 10", False, 1),
            ("Rent is 12", True, 2),
        ):
            change = DocumentSummaryService.revise(self.owner, *ids, text).value
            assert change is not None
            self.assertEqual((change.created, change.version), (created, version))

    def test_a_malformed_id_is_refused_like_a_missing_one(self):
        refused = DocumentSummaryService.revise(self.owner, 0, self.corpus.pk, "Text")
        self.assertFalse(refused.ok)
        for document, corpus in (
            ("x", self.corpus.pk),
            (self.document.pk, "x"),
            (None, None),
        ):
            with self.subTest(document=document, corpus=corpus):
                self.assertEqual(
                    DocumentSummaryService.revise(self.owner, document, corpus, "Text"),
                    refused,
                )

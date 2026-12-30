"""Who can find what. One deal room, every search surface.

The rule under test is ``shared/services/authorization/retrieval.py``. A search
finds what its caller can already list, and nothing else:

1. inside a **corpus**, the corpus view: corpus READ covers every live document
   of that corpus and the rows on it;
2. outside a corpus, a **document** needs its own grant, unless the row belongs
   to a readable corpus that the document is a live member of;
3. a row's **source** (an analysis or extract) must be visible to the caller.

Who wrote a row, and whether it is flagged public, changes nothing.

The cast
--------
* **Olivia** owns the deal room and everything in it.
* **Dana** was given the deal room and one document, the lease.
* **Ravi** was given the deal room and no document.
* **Sam** was given the lease and not the deal room.
* **A visitor** has no account.

Each test reads as a sentence about one of them. The helpers return the text
of what a search found, so an assertion names the passage that leaked or went
missing.
"""

import hashlib
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from config.graphql.discover_queries import _cached_query_vector
from config.graphql.schema import schema
from config.graphql.testing import Client
from opencontractserver.analyzer.models import Analysis, Analyzer, GremlinEngine
from opencontractserver.annotations.models import (
    RELATIONSHIP_LABEL,
    Annotation,
    AnnotationLabel,
    Note,
    Relationship,
    StructuralAnnotationSet,
)
from opencontractserver.annotations.services import AnnotationService
from opencontractserver.constants.annotations import (
    OC_SUBTREE_GROUP_LABEL_NAME,
    SEMANTIC_SEARCH_MAX_OFFSET,
    SEMANTIC_SEARCH_MAX_RESULTS,
)
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.extracts.models import Extract, Fieldset
from opencontractserver.llms.agents.core_agents import (
    AgentConfig,
    CoreConversationManager,
    _aget_conversation_visible_to_user,
)
from opencontractserver.llms.tools.core_tools.notes import (
    get_notes_for_document_corpus,
    search_document_notes,
)
from opencontractserver.llms.tools.pydantic_ai_tools import _check_target_permissions
from opencontractserver.llms.tools.tool_factory import build_inject_params_for_context
from opencontractserver.llms.tools.tool_registry import ToolFunctionRegistry
from opencontractserver.llms.vector_stores.core_conversation_vector_stores import (
    CoreChatMessageVectorStore,
    CoreConversationVectorStore,
)
from opencontractserver.llms.vector_stores.core_conversation_vector_stores import (
    VectorSearchQuery as MessageSearchQuery,
)
from opencontractserver.llms.vector_stores.core_relationship_vector_store import (
    CoreRelationshipVectorStore,
    RelationshipVectorSearchQuery,
)
from opencontractserver.llms.vector_stores.core_vector_stores import (
    CoreAnnotationVectorStore,
    VectorSearchQuery,
)
from opencontractserver.llms.vector_stores.evidence import structural_sources
from opencontractserver.mcp.formatters import format_search_block
from opencontractserver.mcp.tools import list_relationships
from opencontractserver.pipeline.utils import get_default_embedder_path
from opencontractserver.shared.services import BaseService
from opencontractserver.tests import embedding_fixtures
from opencontractserver.tests.document_history import delete_document
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

User = get_user_model()

LEASE_CLAUSE = "Lease clause: rent is due on the first"
LEASE_HEADING = "Lease clause heading: Payment"
SIDE_LETTER_CLAUSE = "Side letter clause: the rent is secretly waived"
OLIVIA_NOTE = "Olivia's clause comment: push back on this"
DANA_NOTE = "Dana's clause comment: agreed with counsel"
PRIVATE_FINDING = "Risk clause finding from Olivia's private analysis"
TRASHED_CLAUSE = "Withdrawn clause: superseded term sheet"

VECTOR = [0.5] * 384


def grant_read(user, *objects):
    for obj in objects:
        set_permissions_for_obj_to_user(user, obj, [PermissionTypes.READ])


class DealRoom(TestCase):
    """The shared scenario. Subclasses only ask questions of it."""

    def setUp(self):
        self.embedder = get_default_embedder_path()
        self.olivia = User.objects.create_user(username="olivia")
        self.dana = User.objects.create_user(username="dana")
        self.ravi = User.objects.create_user(username="ravi")
        self.sam = User.objects.create_user(username="sam")

        self.room = Corpus.objects.create(
            title="Deal room", creator=self.olivia, preferred_embedder=self.embedder
        )
        self.lease = self.file_in_room("Lease", "/lease.pdf")
        self.side_letter = self.file_in_room("Side letter", "/side-letter.pdf")
        self.trashed = self.file_in_room("Term sheet", "/term-sheet.pdf", trashed=True)

        grant_read(self.dana, self.room, self.lease)
        grant_read(self.ravi, self.room)
        grant_read(self.sam, self.lease)

        paragraph = AnnotationLabel.objects.create(
            text="Paragraph", creator=self.olivia
        )
        # Parser output: stored once on the file's shared set, with no document.
        self.lease_heading = self.parsed(self.lease, LEASE_HEADING, paragraph)
        self.lease_clause = self.parsed(self.lease, LEASE_CLAUSE, paragraph)
        self.parsed(self.side_letter, SIDE_LETTER_CLAUSE, paragraph)
        self.parsed(self.trashed, TRASHED_CLAUSE, paragraph)
        # Human rows: written on a document inside the room.
        self.olivia_note = self.written(self.olivia, OLIVIA_NOTE, paragraph)
        self.written(self.dana, DANA_NOTE, paragraph)
        self.private_finding = self.written(
            self.olivia, PRIVATE_FINDING, paragraph, created_by_analysis=self.analysis()
        )
        # A block groups a heading with the passages under it.
        self.block = Relationship.objects.create(
            structural_set=self.lease.structural_annotation_set,
            structural=True,
            creator=self.olivia,
            relationship_label=AnnotationLabel.objects.create(
                text=OC_SUBTREE_GROUP_LABEL_NAME,
                label_type=RELATIONSHIP_LABEL,
                creator=self.olivia,
            ),
        )
        self.block.source_annotations.add(self.lease_heading)
        self.block.target_annotations.add(self.lease_clause)
        self.block.add_embedding(
            self.embedder,
            VECTOR,
            configuration=embedding_fixtures.fingerprint(self.embedder),
        )

    # -- building the scenario -------------------------------------------
    def file_in_room(self, title, path, trashed=False):
        document = Document.objects.create(
            title=title,
            creator=self.olivia,
            structural_annotation_set=StructuralAnnotationSet.objects.create(
                content_hash=hashlib.sha256(title.encode()).hexdigest(),
                creator=self.olivia,
                parser_name="test",
                parser_version="1",
            ),
        )
        DocumentPath.objects.create(
            document=document,
            corpus=self.room,
            path=path,
            version_number=1,
            is_current=True,
            is_deleted=False,
            creator=self.olivia,
        )
        if trashed:
            delete_document(self.room, path, self.olivia)
        return document

    def parsed(self, document, text, label):
        return Annotation.objects.create(
            structural_set=document.structural_annotation_set,
            structural=True,
            raw_text=text,
            annotation_label=label,
            creator=self.olivia,
            page=1,
        )

    def written(self, author, text, label, **extra):
        return Annotation.objects.create(
            document=self.lease,
            corpus=self.room,
            raw_text=text,
            annotation_label=label,
            creator=author,
            page=1,
            **extra,
        )

    def analysis(self):
        gremlin = GremlinEngine.objects.create(url="http://g:1", creator=self.olivia)
        analyzer = Analyzer.objects.create(
            id="DEAL.ROOM", host_gremlin=gremlin, creator=self.olivia, description="-"
        )
        return Analysis.objects.create(
            analyzer=analyzer, analyzed_corpus=self.room, creator=self.olivia
        )

    # -- asking questions of it ------------------------------------------
    def found(self, user, **scope):
        """Text of every annotation a search in ``scope`` hands to ``user``."""
        store = CoreAnnotationVectorStore(
            user_id=getattr(user, "pk", None), embedder_path=self.embedder, **scope
        )
        hits = store.search(VectorSearchQuery(similarity_top_k=100))
        return {hit.annotation.raw_text for hit in hits}

    def found_everywhere(self, user):
        """Text found by the cross-corpus search, which names no scope."""
        hits = CoreAnnotationVectorStore.global_search(user.pk, "clause", mode="fts")
        return {hit.annotation.raw_text for hit in hits}

    def in_room(self, **more):
        return {"corpus_id": self.room.pk, **more}


class ACorpusGrantCoversItsDocuments(DealRoom):
    """Rule 1. Inside a corpus, search finds exactly what the corpus view lists."""

    def test_search_in_the_room_finds_exactly_what_the_room_lists(self):
        for user in (self.olivia, self.dana, self.ravi, self.sam, None):
            listed = AnnotationService.get_corpus_annotations(
                self.room.pk, user or AnonymousUser()
            ).values_list("raw_text", flat=True)
            with self.subTest(user=getattr(user, "username", "a visitor")):
                self.assertEqual(self.found(user, **self.in_room()), set(listed))

    def test_ravi_holds_only_the_room_and_finds_every_live_document_in_it(self):
        in_room = self.found(self.ravi, **self.in_room())
        self.assertIn(LEASE_CLAUSE, in_room)
        self.assertIn(SIDE_LETTER_CLAUSE, in_room)
        self.assertNotIn(TRASHED_CLAUSE, in_room)

    def test_ravi_can_search_one_document_of_the_room(self):
        scope = self.in_room(document_id=self.lease.pk)
        on_the_lease = self.found(self.ravi, **scope)
        self.assertIn(LEASE_CLAUSE, on_the_lease)
        self.assertNotIn(SIDE_LETTER_CLAUSE, on_the_lease)

    def test_dana_finds_the_side_letter_through_the_room_only(self):
        """She holds the room, so the room's search covers it. She was never
        given the side letter itself, so a search that names no corpus does
        not reach its text."""
        self.assertIn(SIDE_LETTER_CLAUSE, self.found(self.dana, **self.in_room()))
        self.assertNotIn(SIDE_LETTER_CLAUSE, self.found_everywhere(self.dana))
        on_its_own = self.found(self.dana, document_id=self.side_letter.pk)
        self.assertNotIn(SIDE_LETTER_CLAUSE, on_its_own)


class OutsideACorpusADocumentNeedsItsOwnGrant(DealRoom):
    """Rule 2. No corpus grant, a trashed file or a stranger file: no results."""

    def test_across_corpora_ravi_finds_room_comments_but_no_parser_output(self):
        """Comments belong to the room he holds. Parser output belongs to no
        corpus, so across corpora it follows the document's own grant."""
        self.assertEqual(self.found_everywhere(self.ravi), {OLIVIA_NOTE, DANA_NOTE})

    def test_sam_holds_the_lease_but_not_the_room(self):
        self.assertEqual(self.found(self.sam, **self.in_room()), set())

    def test_sam_still_finds_the_lease_on_its_own(self):
        self.assertIn(LEASE_CLAUSE, self.found(self.sam, document_id=self.lease.pk))

    def test_a_forbidden_room_looks_like_a_room_that_does_not_exist(self):
        nowhere = {"corpus_id": self.room.pk + 10_000}
        self.assertEqual(self.found(self.sam, **self.in_room()), set())
        self.assertEqual(self.found(self.sam, **nowhere), set())

    def test_nobody_finds_a_document_in_the_trash(self):
        self.assertNotIn(TRASHED_CLAUSE, self.found(self.olivia, **self.in_room()))
        scope = self.in_room(document_id=self.trashed.pk)
        self.assertEqual(self.found(self.olivia, **scope), set())

    def test_recovery_can_ask_for_the_trash_explicitly(self):
        scope = self.in_room(check_corpus_deletion=False)
        self.assertIn(TRASHED_CLAUSE, self.found(self.olivia, **scope))
        self.assertNotIn(TRASHED_CLAUSE, self.found(self.ravi, **scope))

    def test_unscoped_blocks_need_a_live_or_standalone_copy(self):
        delete_document(self.room, "/lease.pdf", self.olivia)

        def found(**scope):
            return (
                BaseService.filter_retrievable(Relationship, self.olivia, **scope)
                .filter(pk=self.block.pk)
                .exists()
            )

        self.assertFalse(found())
        self.assertFalse(found(document_id=self.lease.pk))
        self.assertTrue(found(history=True))
        standalone = Document.objects.create(
            creator=self.olivia,
            structural_annotation_set=self.lease.structural_annotation_set,
        )
        self.assertTrue(found())
        self.assertTrue(found(document_id=standalone.pk))
        self.assertFalse(found(document_id=self.lease.pk))

    def test_global_hits_need_the_readable_copy_in_the_rows_own_corpus(self):
        elsewhere = Corpus.objects.create(title="Elsewhere", creator=self.dana)
        other_copy = Document.objects.create(
            creator=self.olivia,
            structural_annotation_set=self.lease.structural_annotation_set,
        )
        DocumentPath.objects.create(
            document=other_copy,
            corpus=elsewhere,
            path="/copy.pdf",
            version_number=1,
            is_current=True,
            is_deleted=False,
            creator=self.olivia,
        )
        self.block.corpus = elsewhere
        self.block.save()
        comment = Annotation.objects.create(
            document=self.lease,
            corpus=elsewhere,
            creator=self.dana,
            raw_text="Not here",
        )

        def found(row, **scope):
            return (
                BaseService.filter_retrievable(type(row), self.dana, **scope)
                .filter(pk=row.pk)
                .exists()
            )

        for scope in ({}, {"document_id": self.lease.pk}):
            self.assertFalse(found(comment, **scope))
            self.assertFalse(found(self.block, **scope))
        grant_read(self.dana, other_copy)
        self.assertTrue(found(self.block))
        self.assertFalse(found(self.block, document_id=self.lease.pk))
        self.assertFalse(found(comment))
        store = CoreRelationshipVectorStore(
            user_id=self.dana.pk, embedder_path=self.embedder
        )
        (hit,) = store.search(RelationshipVectorSearchQuery(query_embedding=VECTOR))
        self.assertEqual(hit.document_id, other_copy.pk)
        self.assertEqual(hit.corpus_id, elsewhere.pk)
        delete_document(elsewhere, "/copy.pdf", self.olivia)
        self.assertFalse(found(self.block))

    def test_a_document_is_not_searchable_through_a_room_it_never_joined(self):
        elsewhere = Corpus.objects.create(title="Other room", creator=self.olivia)
        scope = {"corpus_id": elsewhere.pk, "document_id": self.lease.pk}
        self.assertEqual(self.found(self.olivia, **scope), set())

    def test_dana_loses_her_own_comment_when_she_loses_the_room(self):
        """Her comment lives in the room, so it leaves her search with it."""
        self.assertIn(DANA_NOTE, self.found(self.dana, document_id=self.lease.pk))
        set_permissions_for_obj_to_user(self.dana, self.room, [])
        on_the_lease = self.found(self.dana, document_id=self.lease.pk)
        self.assertNotIn(DANA_NOTE, on_the_lease)
        self.assertIn(LEASE_CLAUSE, on_the_lease)


class PrivateSourcesStayPrivate(DealRoom):
    """Rule 3. An analysis or extract decides who sees what it produced."""

    def setUp(self):
        super().setUp()
        # Publishing a corpus marks every row in it public, including rows
        # whose analysis or extract was never opened to visitors.
        self.library = Corpus.objects.create(
            title="Library", creator=self.olivia, is_public=True
        )
        self.book = Document.objects.create(
            title="Book", creator=self.olivia, is_public=True
        )
        DocumentPath.objects.create(
            document=self.book,
            corpus=self.library,
            path="/book.pdf",
            version_number=1,
            is_current=True,
            is_deleted=False,
            creator=self.olivia,
        )
        extract = Extract.objects.create(
            name="Terms",
            corpus=self.library,
            creator=self.olivia,
            fieldset=Fieldset.objects.create(name="Fields", creator=self.olivia),
        )
        analysis = self.analysis_of(self.library)
        self.published("Published clause comment")
        self.published("Clause pulled out by an extract", created_by_extract=extract)
        self.published(
            "Clause flagged by a private analysis", created_by_analysis=analysis
        )

    def analysis_of(self, corpus):
        analyzer = Analyzer.objects.get(id="DEAL.ROOM")
        return Analysis.objects.create(
            analyzer=analyzer, analyzed_corpus=corpus, creator=self.olivia
        )

    def published(self, text, **source):
        return Annotation.objects.create(
            document=self.book,
            corpus=self.library,
            raw_text=text,
            creator=self.olivia,
            is_public=True,
            page=1,
            **source,
        )

    def test_olivia_finds_the_result_of_her_own_analysis(self):
        self.assertIn(PRIVATE_FINDING, self.found(self.olivia, **self.in_room()))

    def test_dana_does_not_find_the_result_of_olivias_analysis(self):
        self.assertNotIn(PRIVATE_FINDING, self.found(self.dana, **self.in_room()))
        self.assertNotIn(PRIVATE_FINDING, self.found_everywhere(self.dana))

    def test_a_visitor_finds_published_comments_in_a_public_library(self):
        in_library = self.found(None, corpus_id=self.library.pk)
        self.assertEqual(in_library, {"Published clause comment"})

    def test_a_visitor_finds_nothing_in_the_private_deal_room(self):
        self.assertEqual(self.found(None, **self.in_room()), set())


class WhoWroteARowDoesNotMatter(DealRoom):
    """Neither the author nor the public flag decides what a search finds."""

    def test_dana_finds_olivias_comment_in_the_room_they_share(self):
        in_room = self.found(self.dana, **self.in_room())
        self.assertIn(DANA_NOTE, in_room)
        self.assertIn(OLIVIA_NOTE, in_room)

    def test_flagging_a_row_public_opens_nothing(self):
        """Sam holds the lease and not the room the comment lives in."""
        Annotation.objects.filter(pk=self.olivia_note.pk).update(is_public=True)
        self.assertNotIn(OLIVIA_NOTE, self.found(self.sam, document_id=self.lease.pk))
        self.assertNotIn(OLIVIA_NOTE, self.found_everywhere(self.sam))
        self.assertEqual(self.found(self.sam, **self.in_room()), set())


class SearchNeverFindsMoreThanAListShows(DealRoom):
    """The safety net. Whatever a search returns, the same scope would list."""

    def listed(self, rows):
        return set(rows.values_list("raw_text", flat=True))

    def test_every_result_is_a_row_the_same_person_can_list_in_that_scope(self):
        for user in (self.olivia, self.dana, self.ravi, self.sam):
            in_room = self.listed(
                AnnotationService.get_corpus_annotations(self.room.pk, user)
            )
            anywhere = self.listed(BaseService.filter_visible(Annotation, user))
            for scope, listable in (
                (self.in_room(), in_room),
                (self.in_room(document_id=self.lease.pk), in_room),
                ({"document_id": self.lease.pk}, anywhere),
            ):
                with self.subTest(user=user.username, scope=scope):
                    self.assertLessEqual(self.found(user, **scope), listable)
            with self.subTest(user=user.username, scope="everywhere"):
                self.assertLessEqual(self.found_everywhere(user), anywhere)


class EverySurfaceUsesTheSameScope(DealRoom):
    """Blocks, evidence, MCP and agent tools follow the annotation search."""

    def blocks(self, user):
        store = CoreRelationshipVectorStore(user_id=user.pk, corpus_id=self.room.pk)
        return store.search(RelationshipVectorSearchQuery(query_embedding=VECTOR))

    def test_dana_finds_the_lease_block_with_its_full_text(self):
        (block,) = self.blocks(self.dana)
        self.assertIn(LEASE_HEADING, block.block_text)
        self.assertIn(LEASE_CLAUSE, block.block_text)
        self.assertEqual(block.document_id, self.lease.pk)
        self.assertEqual(block.corpus_id, self.room.pk)
        formatted = format_search_block(block)
        self.assertEqual(formatted["document_title"], self.lease.title)
        self.assertEqual(formatted["document_slug"], self.lease.slug)

    def test_graphql_relationship_links_to_the_eligible_document(self):
        client = Client(schema, context_value=SimpleNamespace(user=self.dana))
        with patch.object(
            CoreRelationshipVectorStore,
            "_generate_query_embedding",
            return_value=VECTOR,
        ):
            result = client.execute(
                """
                query Search($id: ID!) {
                    semanticSearchRelationships(query: "clause", corpusId: $id) { documentId corpusId }
                }
                """,
                variables={"id": to_global_id("CorpusType", self.room.pk)},
            )
        self.assertIsNone(result.get("errors"), result.get("errors"))
        self.assertEqual(
            result["data"]["semanticSearchRelationships"],
            [{"documentId": str(self.lease.pk), "corpusId": str(self.room.pk)}],
        )

    def test_blocks_and_citations_choose_the_same_live_copy(self):
        copy = self.file_in_room("A copy", "/copy.pdf")
        copy.structural_annotation_set = self.lease.structural_annotation_set
        copy.save()
        store = CoreAnnotationVectorStore(user_id=self.dana.pk, corpus_id=self.room.pk)

        def cited():
            sources = structural_sources(store, store.search(VectorSearchQuery()))
            return sources[self.lease.structural_annotation_set_id].document_id

        # Both copies are live in the room, so the first by slug names the hit.
        self.assertEqual(cited(), copy.pk)
        self.assertEqual(self.blocks(self.dana)[0].document_id, copy.pk)
        # A copy in the trash can no longer name it.
        delete_document(self.room, "/copy.pdf", self.olivia)
        self.assertEqual(cited(), self.lease.pk)
        self.assertEqual(self.blocks(self.dana)[0].document_id, self.lease.pk)

    def test_block_context_never_discloses_a_hidden_endpoint_id(self):
        self.block.target_annotations.add(self.private_finding)
        store = CoreAnnotationVectorStore(user_id=self.dana.pk, corpus_id=self.room.pk)

        def context():
            (hit,) = store.search(
                VectorSearchQuery(filters={"raw_text": "rent is due"})
            )
            return hit.block_context

        block = context()
        self.assertEqual(block.target_annotation_ids, [self.lease_clause.pk])
        self.assertNotIn(PRIVATE_FINDING, block.block_text)
        self.block.source_annotations.set([self.private_finding])
        self.assertIsNone(context())

    def test_ravi_finds_the_block_through_the_room(self):
        (block,) = self.blocks(self.ravi)
        self.assertIn(LEASE_CLAUSE, block.block_text)

    def test_sam_finds_no_block_in_a_room_he_cannot_open(self):
        self.assertEqual(self.blocks(self.sam), [])

    def test_a_search_hit_carries_its_block_for_dana(self):
        store = CoreAnnotationVectorStore(user_id=self.dana.pk, corpus_id=self.room.pk)
        hits = store.search(
            VectorSearchQuery(similarity_top_k=100, filters={"raw_text": "rent is due"})
        )
        (hit,) = hits
        assert hit.block_context is not None
        self.assertEqual(hit.block_context.source_text, LEASE_HEADING)

    def test_evidence_names_a_live_document_for_every_parser_hit(self):
        store = CoreAnnotationVectorStore(user_id=self.dana.pk, corpus_id=self.room.pk)
        hits = store.search(VectorSearchQuery(similarity_top_k=100))
        sources = structural_sources(store, hits)
        titles = {source.title for source in sources.values()}
        self.assertEqual(titles, {"Lease", "Side letter"})

    def test_a_readable_relationship_does_not_carry_a_hidden_endpoint(self):
        """MCP lists the edge for Dana and leaves out the private finding."""
        edge = Relationship.objects.create(
            document=self.lease,
            corpus=self.room,
            creator=self.olivia,
            relationship_label=AnnotationLabel.objects.create(
                text="supports", label_type=RELATIONSHIP_LABEL, creator=self.olivia
            ),
        )
        edge.source_annotations.add(self.olivia_note)
        edge.target_annotations.add(self.private_finding)

        listing = str(list_relationships(self.room.slug, user=self.dana))
        self.assertIn(OLIVIA_NOTE, listing)
        self.assertNotIn(PRIVATE_FINDING, listing)
        self.assertIn(
            PRIVATE_FINDING, str(list_relationships(self.room.slug, user=self.olivia))
        )

    def test_a_link_tool_cannot_be_pointed_at_someone_elses_row(self):
        """The model supplies ``entity_id``. The wrapper checks it like any ID."""
        tool = ToolFunctionRegistry.get().to_core_tool("create_markdown_link")
        assert tool is not None
        ctx: Any = SimpleNamespace(
            deps=SimpleNamespace(document_id=None, corpus_id=None)
        )

        def link(user, entity_type, entity_id):
            return async_to_sync(_check_target_permissions)(
                ctx,
                user,
                {"entity_type": entity_type, "entity_id": entity_id},
                tool=tool,
            )

        link(self.dana, "document", self.lease.pk)
        link(self.dana, "corpus", self.room.pk)
        for entity_type, entity_id in (
            ("annotation", self.private_finding.pk),
            ("document", self.side_letter.pk),
            ("corpus", self.room.pk + 10_000),
        ):
            with self.subTest(entity_type=entity_type), self.assertRaises(
                PermissionError
            ):
                link(self.dana, entity_type, entity_id)
        with self.assertRaises(PermissionError):
            link(self.sam, "corpus", self.room.pk)


class NotesFollowTheirReaders(DealRoom):
    """Agent note tools show a note only to someone who may read it."""

    ROOM_NOTE = "Counter at four percent"

    def setUp(self):
        super().setUp()
        Note.objects.create(
            document=self.lease,
            corpus=self.room,
            creator=self.olivia,
            title="Negotiation",
            content=self.ROOM_NOTE,
        )

    def notes(self, user, document, corpus=None):
        found = get_notes_for_document_corpus(
            document.pk, corpus.pk if corpus else None, getattr(user, "pk", None)
        )
        return {note["content"] for note in found}

    def test_dana_reads_the_note_in_the_room_she_was_given(self):
        self.assertEqual(self.notes(self.dana, self.lease, self.room), {self.ROOM_NOTE})

    def test_sam_holds_the_lease_and_not_the_room_the_note_lives_in(self):
        self.assertEqual(self.notes(self.sam, self.lease), set())
        found = search_document_notes(self.lease.pk, "percent", user_id=self.sam.pk)
        self.assertEqual(found, [])

    def test_a_visitor_reads_published_notes_only(self):
        library = Corpus.objects.create(
            title="Library", creator=self.olivia, is_public=True
        )
        book = Document.objects.create(
            title="Book", creator=self.olivia, is_public=True
        )
        for title, published in (("Reading guide", True), ("Editor's draft", False)):
            Note.objects.create(
                document=book,
                corpus=library,
                creator=self.olivia,
                title=title,
                content=title,
                is_public=published,
            )
        self.assertEqual(self.notes(None, book, library), {"Reading guide"})
        self.assertEqual(
            self.notes(self.olivia, book, library), {"Reading guide", "Editor's draft"}
        )

    def test_the_model_cannot_choose_whose_notes_it_reads(self):
        """The factory binds the acting user, including "nobody", and hides it."""
        for name in ("get_document_notes", "search_document_notes"):
            tool = ToolFunctionRegistry.get().to_core_tool(name)
            assert tool is not None
            bound = build_inject_params_for_context(tool, user_id=None)
            with self.subTest(tool=name):
                self.assertIn("user_id", bound)
                self.assertIsNone(bound["user_id"])


class CallersCannotWidenASearch(DealRoom):
    """Inputs that come from a client or a model are bounded and named."""

    def test_only_named_filters_reach_the_database(self):
        store = CoreAnnotationVectorStore(
            user_id=self.olivia.pk, corpus_id=self.room.pk
        )
        named = VectorSearchQuery(similarity_top_k=5, filters={"label": "paragraph"})
        self.assertTrue(store.search(named))
        # ``creator__email`` would answer yes or no about any related column.
        probe = VectorSearchQuery(similarity_top_k=5, filters={"creator__email": "@"})
        with self.assertRaises(ValueError):
            store.search(probe)

    def test_missing_and_forbidden_corpora_never_invoke_an_embedder(self):
        client = Client(schema, context_value=SimpleNamespace(user=self.sam))
        query = """
            query Search($id: ID!) {
                semanticSearch(query: "clause", corpusId: $id) { similarityScore }
                semanticSearchRelationships(query: "clause", corpusId: $id) { similarityScore }
            }
        """
        with patch(
            "opencontractserver.llms.vector_stores.base_vector_store.get_embedder"
        ) as embedder:
            for pk in (self.room.pk, self.room.pk + 10000):
                result = client.execute(
                    query, variables={"id": to_global_id("CorpusType", pk)}
                )
                embedder.assert_not_called()
                self.assertEqual(
                    result,
                    {"data": {"semanticSearch": [], "semanticSearchRelationships": []}},
                )

    def test_search_stops_after_the_last_permitted_offset(self):
        client = Client(schema, context_value=SimpleNamespace(user=self.olivia))
        query = """
            query Search($offset: Int, $limit: Int) {
                semanticSearch(query: "clause", limit: $limit, offset: $offset) { similarityScore }
                semanticSearchRelationships(query: "clause", limit: $limit, offset: $offset) { similarityScore }
            }
        """
        for offset, limit, expected in (
            (
                SEMANTIC_SEARCH_MAX_OFFSET,
                100000,
                SEMANTIC_SEARCH_MAX_RESULTS + SEMANTIC_SEARCH_MAX_OFFSET,
            ),
            (SEMANTIC_SEARCH_MAX_OFFSET + 1, 20, 0),
            (100000000, 20, 0),
            (None, None, 50),
            (-1, 20, 20),
            (0, 0, 0),
            (0, -1, 0),
        ):
            with self.subTest(offset=offset, limit=limit), patch.object(
                CoreAnnotationVectorStore, "global_search", return_value=[]
            ) as annotations, patch.object(
                CoreRelationshipVectorStore, "search", return_value=[]
            ) as relationships:
                result = client.execute(
                    query, variables={"offset": offset, "limit": limit}
                )
                self.assertEqual(
                    result,
                    {"data": {"semanticSearch": [], "semanticSearchRelationships": []}},
                )
                if expected:
                    self.assertEqual(
                        annotations.call_args.kwargs["top_k"], expected * 3
                    )
                    self.assertEqual(
                        relationships.call_args.args[0].similarity_top_k, expected
                    )
                else:
                    annotations.assert_not_called()
                    relationships.assert_not_called()

    def test_null_top_k_uses_each_fields_default_and_large_requests_are_capped(self):
        client = Client(schema, context_value=SimpleNamespace(user=self.olivia))
        query = """
            query Search($k: Int, $id: ID!) {
                searchConversations(query: "clause", corpusId: $id, topK: $k) { edges { node { id } } }
                searchMessages(query: "clause", corpusId: $id, topK: $k) { id }
            }
        """
        for k, expected in (
            (None, (100, 10)),
            (3, (3, 3)),
            (100000, (SEMANTIC_SEARCH_MAX_RESULTS, SEMANTIC_SEARCH_MAX_RESULTS)),
            (0, None),
            (-1, None),
        ):
            with self.subTest(top_k=k), patch.object(
                CoreConversationVectorStore, "search", return_value=[]
            ) as conversations, patch.object(
                CoreChatMessageVectorStore, "search", return_value=[]
            ) as messages:
                result = client.execute(
                    query,
                    variables={"id": to_global_id("CorpusType", self.room.pk), "k": k},
                )
                self.assertIsNone(result.get("errors"), result.get("errors"))
                if expected is None:
                    conversations.assert_not_called()
                    messages.assert_not_called()
                    continue
                self.assertEqual(
                    (
                        conversations.call_args.args[0].similarity_top_k,
                        messages.call_args.args[0].similarity_top_k,
                    ),
                    expected,
                )


class ConversationsAreStorageToo(DealRoom):
    """A chat history is replayed to the model, so writing to it is guarded."""

    def setUp(self):
        super().setUp()
        self.thread = Conversation.objects.create(
            title="Rent questions",
            creator=self.olivia,
            chat_with_corpus=self.room,
            conversation_type=ConversationTypeChoices.THREAD,
        )

    def resume(self, user, **scope):
        return async_to_sync(_aget_conversation_visible_to_user)(
            self.thread.pk, user.pk, **scope
        )

    def test_dana_can_continue_a_room_thread_from_inside_the_room(self):
        self.assertEqual(
            self.resume(self.dana, chat_with_corpus=self.room), self.thread
        )

    def test_a_thread_cannot_be_continued_from_another_context(self):
        """Otherwise sources retrieved elsewhere are written into this thread."""
        elsewhere = Corpus.objects.create(title="Dana's room", creator=self.dana)
        self.assertIsNone(self.resume(self.dana, chat_with_corpus=elsewhere))
        self.assertIsNone(self.resume(self.dana, chat_with_document=self.lease))

    def test_a_locked_thread_cannot_be_continued(self):
        Conversation.objects.filter(pk=self.thread.pk).update(is_locked=True)
        self.assertIsNone(self.resume(self.dana, chat_with_corpus=self.room))

    def test_a_document_thread_keeps_its_corpus_binding(self):
        self.thread.chat_with_document = self.lease
        self.thread.save()
        elsewhere = Corpus.objects.create(title="Other room", creator=self.dana)

        def resume(corpus, conversation_id):
            manager = async_to_sync(CoreConversationManager.create_for_document)(
                corpus,
                self.lease,
                self.dana.pk,
                AgentConfig(),
                conversation_id=conversation_id,
            )
            return manager.conversation

        self.assertEqual(resume(self.room, self.thread.pk), self.thread)
        replacement = resume(elsewhere, self.thread.pk)
        self.assertNotEqual(replacement, self.thread)
        self.assertEqual(resume(elsewhere, replacement.pk), replacement)
        self.assertNotEqual(resume(None, self.thread.pk), self.thread)
        self.assertIsNone(self.resume(self.dana, chat_with_corpus=self.room))

    def test_search_does_not_match_a_message_a_moderator_removed(self):
        from django.utils import timezone

        ChatMessage.objects.create(
            conversation=self.thread,
            creator=self.olivia,
            msg_type="HUMAN",
            content="the buyer is codename nightingale",
            deleted_at=timezone.now(),
        )
        client = Client(schema, context_value=SimpleNamespace(user=self.dana))

        def threads(text):
            result = client.execute(
                "query D($t: String!){ discoverDiscussions(textSearch:$t){ title } }",
                variables={"t": text},
            )
            self.assertIsNone(result.get("errors"), result.get("errors"))
            return [row["title"] for row in result["data"]["discoverDiscussions"]]

        self.assertEqual(threads("Rent questions"), ["Rent questions"])
        self.assertEqual(threads("nightingale"), [])


class DiscussionSearchFindsWhatDiscussionsList(DealRoom):
    """Message search reads ``authorization/discussions.py``, like the views.

    Olivia and Dana talk in a thread of the deal room. Olivia also keeps a
    private chat with the room, which no grant on the room opens.
    """

    THREAD_OLIVIA = "Olivia in the thread: the rent clause is settled"
    THREAD_DANA = "Dana in the thread: counsel agrees on the rent clause"
    CHAT_OLIVIA = "Olivia in her private chat: our walk-away price is nine"

    def setUp(self):
        super().setUp()
        thread = self.conversation(ConversationTypeChoices.THREAD)
        self.say(thread, self.olivia, self.THREAD_OLIVIA)
        self.say(thread, self.dana, self.THREAD_DANA)
        self.say(
            self.conversation(ConversationTypeChoices.CHAT),
            self.olivia,
            self.CHAT_OLIVIA,
        )

    def conversation(self, kind):
        return Conversation.objects.create(
            title=kind,
            creator=self.olivia,
            chat_with_corpus=self.room,
            conversation_type=kind,
        )

    def say(self, conversation, author, text):
        message = ChatMessage.objects.create(
            conversation=conversation, creator=author, msg_type="HUMAN", content=text
        )
        message.add_embedding(
            self.embedder,
            VECTOR,
            configuration=embedding_fixtures.fingerprint(self.embedder),
        )
        return message

    def said(self, user):
        """Text of every room message a search hands to ``user``."""
        store = CoreChatMessageVectorStore(
            user_id=getattr(user, "pk", None),
            corpus_id=self.room.pk,
            embedder_path=self.embedder,
        )
        hits = store.search(
            MessageSearchQuery(query_embedding=VECTOR, similarity_top_k=100)
        )
        return {hit.message.content for hit in hits}

    def listed(self, user):
        """Text of every room message the discussion views show ``user``."""
        return set(
            BaseService.filter_visible(ChatMessage, user)
            .filter(conversation__chat_with_corpus=self.room)
            .values_list("content", flat=True)
        )

    def test_each_person_finds_exactly_the_messages_they_can_list(self):
        for user in (self.olivia, self.dana, self.ravi, self.sam, None):
            with self.subTest(user=getattr(user, "username", "a visitor")):
                self.assertEqual(self.said(user), self.listed(user))

    def test_olivia_finds_her_thread_and_her_private_chat(self):
        self.assertEqual(
            self.said(self.olivia),
            {self.THREAD_OLIVIA, self.THREAD_DANA, self.CHAT_OLIVIA},
        )

    def test_dana_finds_the_thread_but_not_olivias_private_chat(self):
        self.assertEqual(self.said(self.dana), {self.THREAD_OLIVIA, self.THREAD_DANA})

    def test_sam_and_a_visitor_find_nothing_said_in_the_room(self):
        self.assertEqual(self.said(self.sam), set())
        self.assertEqual(self.said(None), set())

    def test_dana_keeps_only_her_own_message_when_she_loses_the_room(self):
        """An author can always read back what they wrote, in a list or a search."""
        set_permissions_for_obj_to_user(self.dana, self.room, [])
        self.assertEqual(self.said(self.dana), {self.THREAD_DANA})

    def test_an_account_that_no_longer_exists_finds_nothing(self):
        store = CoreChatMessageVectorStore(
            user_id=10**9, corpus_id=self.room.pk, embedder_path=self.embedder
        )
        query = MessageSearchQuery(query_embedding=VECTOR, similarity_top_k=100)
        self.assertEqual(store.search(query), [])
        self.assertEqual(async_to_sync(store.async_search)(query), [])


class DiscoverReadsOnlyWhatItShows(DealRoom):
    """A document search shows titles. It must not load every annotation."""

    def test_finding_documents_loads_no_annotations_notes_or_relationships(self):
        for document in (self.lease, self.side_letter):
            document.add_embedding(
                self.embedder,
                VECTOR,
                configuration=embedding_fixtures.fingerprint(self.embedder),
            )
        _cached_query_vector.cache_clear()
        self.addCleanup(_cached_query_vector.cache_clear)
        client = Client(schema, context_value=SimpleNamespace(user=self.olivia))
        with patch(
            "config.graphql.discover_queries._query_vector", return_value=VECTOR
        ), CaptureQueriesContext(connection) as queries:
            result = client.execute(
                '{ discoverDocuments(textSearch: "lease") { title creator { slug } } }'
            )
        self.assertIsNone(result.get("errors"), result.get("errors"))
        titles = {row["title"] for row in result["data"]["discoverDocuments"]}
        self.assertEqual(titles, {"Lease", "Side letter"})
        loaded = " ".join(query["sql"] for query in queries)
        for table in (
            "annotations_annotation",
            "annotations_note",
            "annotations_relationship",
            "documents_documentanalysisrow",
        ):
            with self.subTest(table=table):
                self.assertNotIn(f'FROM "{table}"', loaded)


class TheRuleItself(DealRoom):
    """``BaseService.filter_retrievable`` without a store in front of it."""

    def test_no_user_is_a_visitor_not_everyone(self):
        rows = BaseService.filter_retrievable(Annotation, None, corpus_id=self.room.pk)
        self.assertFalse(rows.exists())
        rows = BaseService.filter_retrievable(Annotation, AnonymousUser())
        self.assertFalse(rows.exists())

    def test_the_scope_adds_no_joins_so_an_index_can_stop_early(self):
        """A join or DISTINCT forces the database to rank every row first."""
        for scope in ({}, self.in_room(), {"document_id": self.lease.pk}):
            for model in (Annotation, Relationship):
                query = BaseService.filter_retrievable(model, self.dana, **scope).query
                with self.subTest(model=model.__name__, scope=scope):
                    joined = [a for a, uses in query.alias_refcount.items() if uses]
                    self.assertFalse(query.distinct)
                    self.assertEqual(joined, [model._meta.db_table])

    def test_a_search_costs_the_same_number_of_queries_at_any_size(self):
        store = CoreAnnotationVectorStore(user_id=self.dana.pk, corpus_id=self.room.pk)
        query = VectorSearchQuery(similarity_top_k=100)
        # The user and the rows, then for block context: the user again, the
        # groups and their two scoped endpoint lists (including text).
        with self.assertNumQueries(6):
            store.search(query)
        for number in range(40):
            self.parsed(self.lease, f"Lease clause {number}", None)
        with self.assertNumQueries(6):
            store.search(query)

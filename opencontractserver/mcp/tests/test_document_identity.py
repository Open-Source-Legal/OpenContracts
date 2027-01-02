"""An MCP client can name one document of a corpus, whoever else uses its slug.

Document slugs are unique per creator only, and several people can add documents to a
corpus. Here Ann and Bob both write to Ann's corpus ``Deals``, and each adds an "NDA".
"""

import json
from typing import Any
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.db import connection
from django.test import (
    SimpleTestCase,
    TestCase,
    TransactionTestCase,
    override_settings,
)
from django.test.utils import CaptureQueriesContext
from mcp.shared.exceptions import MCPError
from mcp.types import (
    INVALID_PARAMS,
    CallToolRequestParams,
    ReadResourceRequestParams,
)
from walls import barriers

from opencontractserver.annotations.models import (
    TOKEN_LABEL,
    Annotation,
    AnnotationLabel,
    Relationship,
    StructuralAnnotationSet,
)
from opencontractserver.constants.discovery import MAX_AMBIGUOUS_DOCUMENTS_LISTED
from opencontractserver.conversations.models import (
    Conversation,
    ConversationTypeChoices,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import CorpusDocumentService
from opencontractserver.documents.models import Document
from opencontractserver.mcp import server, tools
from opencontractserver.mcp.formatters import format_search_block
from opencontractserver.mcp.tests.test_corpus_identity import _ScopedEndpointClient
from opencontractserver.mcp.tests.test_mcp import _MCPAsyncRunMixin
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

User = get_user_model()

DEALS = "Ann-Author/Deals"
ANN_NDA = "Ann-Author:NDA-2"
BOB_NDA = "Bob-Builder:NDA-2"
# The tools that take a document, and where each puts the rows that are in it.
DOCUMENT_TOOLS = {
    "get_document_text": "text",
    "list_annotations": "annotations",
    "list_relationships": "relationships",
    "list_threads": "threads",
}

walls_enforced = override_settings(WALLS_ENFORCE_WALLS=True)


class _TwoNDAsFixture:
    """Ann's and Bob's "NDA" in one corpus, which Rita can read and Otto cannot."""

    def setUp(self):
        self.ann, self.bob, self.rita, self.otto = (
            User.objects.create_user(username=slug, slug=slug, password="testpass123")
            for slug in ("Ann-Author", "Bob-Builder", "Rita-Reader", "Otto-Outsider")
        )
        self.corpus = Corpus.objects.create(title="Deals", creator=self.ann)
        set_permissions_for_obj_to_user(self.bob, self.corpus, [P.READ, P.UPDATE])
        set_permissions_for_obj_to_user(self.rita, self.corpus, [P.READ])
        self.label = AnnotationLabel.objects.create(
            text="Term", label_type=TOKEN_LABEL, creator=self.ann
        )
        self.ann_nda, self.bob_nda = (
            self.add_document(user, "NDA") for user in (self.ann, self.bob)
        )
        # The situation under test: one corpus, two documents, one slug.
        assert self.ann_nda.slug == self.bob_nda.slug == "NDA-2"

    def add_document(self, user, title: str) -> Document:
        """Add a document as ``user``, with an annotation, a relationship, a thread."""
        words = f"{title} by {user.slug}"
        document, _, error = CorpusDocumentService.add_document_to_corpus(
            user,
            Document.objects.create(
                title=title,
                creator=user,
                txt_extract_file=ContentFile(words.encode(), name="nda.txt"),
            ),
            self.corpus,
        )
        assert document is not None, error
        annotation = Annotation.objects.create(
            document=document,
            corpus=self.corpus,
            raw_text=words,
            annotation_label=self.label,
            creator=user,
        )
        relationship = Relationship.objects.create(
            document=document, corpus=self.corpus, creator=user
        )
        relationship.source_annotations.add(annotation)
        Conversation.objects.create(
            title=words,
            creator=user,
            is_public=True,
            conversation_type=ConversationTypeChoices.THREAD,
            chat_with_corpus=self.corpus,
            chat_with_document=document,
        )
        return document

    def words_in(self, tool: str, result: dict) -> set[str]:
        """The text in the result of a tool, which says whose document it is from."""
        found = result[DOCUMENT_TOOLS[tool]]
        if tool == "get_document_text":
            return {found}
        if tool == "list_relationships":
            return {node["text"] for row in found for node in row["source"]}
        key = {"list_annotations": "raw_text", "list_threads": "title"}[tool]
        return {row[key] for row in found}

    def screen(self, user, document: Document) -> None:
        barriers.screen("Conflict", parties=[user], objects=[document])


class DocumentAddressURITest(SimpleTestCase):
    """Resource URIs accept a document with and without its creator."""

    def test_every_combination_of_corpus_and_document(self):
        parse = server.URIParser
        for corpus in ("ann/deals", "deals"):
            for document in ("bob:nda", "nda"):
                with self.subTest(corpus=corpus, document=document):
                    self.assertEqual(
                        parse.parse_document(f"document://{corpus}/{document}"),
                        (corpus, document),
                    )
                    self.assertEqual(
                        parse.parse_annotation(f"annotation://{corpus}/{document}/12"),
                        (corpus, document, 12),
                    )

    def test_malformed_document_is_rejected(self):
        for document in (":nda", "bob:", "a:bob:nda", "ann/bob:nda/extra", "b b:nda"):
            with self.subTest(document=document):
                uri = f"document://ann/deals/{document}"
                self.assertIsNone(server.URIParser.parse_document(uri))


class SharedDocumentSlugServiceTest(_TwoNDAsFixture, TestCase):
    """``CorpusDocumentService`` with a creator, without one, and for a hidden row."""

    def find(self, user, slug="NDA-2", creator_slug=None, **options):
        return CorpusDocumentService.get_corpus_document_by_slug(
            user, self.corpus, slug, creator_slug=creator_slug, **options
        )

    def test_the_creator_decides(self):
        for user in (self.ann, self.bob, self.rita):
            with self.subTest(user=user.slug):
                self.assertEqual(
                    self.find(user, creator_slug="Ann-Author"), self.ann_nda
                )
                self.assertEqual(
                    self.find(user, creator_slug="Bob-Builder"), self.bob_nda
                )

    def test_the_slug_alone_prefers_no_document_also_not_the_users_own(self):
        for user in (self.ann, self.bob, self.rita):
            for creator_slug in (None, ""):
                with (
                    self.subTest(user=user.slug, creator_slug=creator_slug),
                    self.assertRaisesMessage(
                        Document.MultipleObjectsReturned,
                        "Several documents in this corpus share the slug 'NDA-2'. Name "
                        "the creator too, by their document_creator_slug. The matches, "
                        f"as document_creator_slug:document_slug: {ANN_NDA}, {BOB_NDA}",
                    ),
                ):
                    self.find(user, creator_slug=creator_slug)

    def test_the_slug_alone_works_again_when_the_other_document_is_in_the_trash(self):
        self.corpus.remove_document(document=self.ann_nda, user=self.ann)
        self.assertEqual(self.find(self.rita), self.bob_nda)
        with self.assertRaises(Document.DoesNotExist):
            self.find(self.rita, creator_slug="Ann-Author")
        self.assertEqual(
            self.find(self.ann, creator_slug="Ann-Author", include_deleted=True),
            self.ann_nda,
        )
        with self.assertRaises(Document.MultipleObjectsReturned):
            self.find(self.ann, include_deleted=True)

    def test_the_error_lists_a_limited_number_of_documents(self):
        for number in range(MAX_AMBIGUOUS_DOCUMENTS_LISTED - 1):
            writer = User.objects.create_user(username=f"writer-{number}")
            set_permissions_for_obj_to_user(writer, self.corpus, [P.READ, P.UPDATE])
            self.add_document(writer, "NDA")
        with self.assertRaises(Document.MultipleObjectsReturned) as caught:
            self.find(self.rita)
        message = str(caught.exception)
        self.assertEqual(message.count(":NDA-2"), MAX_AMBIGUOUS_DOCUMENTS_LISTED)
        self.assertTrue(message.endswith(", and others"), message)

    def test_an_address_names_the_creator_only_where_the_slug_is_shared(self):
        letter = self.add_document(self.bob, "Side letter")

        def addressed(limit=10):
            return CorpusDocumentService.get_addressed_documents(
                self.rita, self.corpus, limit
            )

        self.assertEqual(
            addressed(),
            [(self.ann_nda, ANN_NDA), (self.bob_nda, BOB_NDA), (letter, letter.slug)],
        )
        for document, address in addressed():
            self.assertEqual(
                CorpusDocumentService.get_corpus_document_by_address(
                    self.rita, self.corpus, address
                ),
                document,
            )
        # Also when the other one is not on the page.
        self.assertEqual(addressed(limit=1), [(self.ann_nda, ANN_NDA)])
        with walls_enforced:
            self.screen(self.rita, self.ann_nda)
            self.assertEqual(
                addressed(), [(self.bob_nda, "NDA-2"), (letter, letter.slug)]
            )

    @walls_enforced
    def test_a_hidden_document_looks_like_a_missing_one(self):
        """Rita reads the corpus, but a wall keeps them from Ann's NDA."""
        self.screen(self.rita, self.ann_nda)
        self.assertEqual(self.find(self.rita), self.bob_nda)
        errors = set()
        for slug, creator_slug in (
            ("NDA-2", "Ann-Author"),  # It is there, behind the wall.
            ("NDA-2", "Nobody"),
            ("NDA-2", "Rita-Reader"),
            ("No-such-NDA", "Ann-Author"),
            ("No-such-NDA", None),
        ):
            with self.assertRaises(Document.DoesNotExist) as caught:
                self.find(self.rita, slug, creator_slug)
            errors.add(str(caught.exception))
        self.assertEqual(len(errors), 1, errors)

    def test_who_cannot_read_the_corpus_is_not_told_that_the_slug_is_shared(self):
        for creator_slug in (None, "Ann-Author", "Bob-Builder"):
            with (
                self.subTest(creator_slug=creator_slug),
                self.assertRaises(Document.DoesNotExist),
            ):
                self.find(self.otto, creator_slug=creator_slug)


class SharedDocumentSlugToolsTest(_TwoNDAsFixture, TestCase):
    """The global tools, called with what ``list_documents`` and searches return."""

    def call(self, tool: str, user=None, **arguments) -> Any:
        return getattr(tools, tool)(
            corpus_slug="Deals", **arguments, user=user or self.rita
        )

    def test_listed_slugs_name_each_document_to_every_tool(self):
        listed = self.call("list_documents")["documents"]
        self.assertEqual(
            [(d["slug"], d["document_creator_slug"]) for d in listed],
            [("NDA-2", "Ann-Author"), ("NDA-2", "Bob-Builder")],
        )
        for document in listed:
            creator = document["document_creator_slug"]
            for tool in DOCUMENT_TOOLS:
                with self.subTest(tool=tool, creator=creator):
                    result = self.call(
                        tool,
                        document_slug=document["slug"],
                        document_creator_slug=creator,
                    )
                    self.assertEqual(self.words_in(tool, result), {f"NDA by {creator}"})

    def test_text_says_whose_document_it_is(self):
        result = self.call(
            "get_document_text",
            document_slug="NDA-2",
            document_creator_slug="Bob-Builder",
        )
        self.assertEqual(result["document_creator_slug"], "Bob-Builder")

    def test_slug_alone_is_refused_when_it_matches_both(self):
        for tool in DOCUMENT_TOOLS:
            for user in (self.ann, self.rita):
                with (
                    self.subTest(tool=tool, user=user.slug),
                    self.assertRaises(Document.MultipleObjectsReturned),
                ):
                    self.call(tool, user, document_slug="NDA-2")

    def test_slug_alone_still_works_when_it_matches_one(self):
        letter = self.add_document(self.bob, "Side letter")
        for tool in DOCUMENT_TOOLS:
            for creator in ({}, {"document_creator_slug": "Bob-Builder"}):
                with self.subTest(tool=tool, **creator):
                    result = self.call(tool, document_slug=letter.slug, **creator)
                    self.assertEqual(
                        self.words_in(tool, result), {"Side letter by Bob-Builder"}
                    )

    def test_the_document_filter_is_still_optional(self):
        for tool in ("list_relationships", "list_threads"):
            with self.subTest(tool=tool):
                self.assertEqual(self.call(tool)["total_count"], 2)
                # Not every document of Bob's, and not silently the whole corpus.
                with self.assertRaises(Document.DoesNotExist):
                    self.call(tool, document_creator_slug="Bob-Builder")

    def test_search_hits_name_the_document_they_are_in(self):
        """Without an embedder, search falls back to the text of annotations."""
        with patch.object(Corpus, "embed_text", side_effect=RuntimeError("offline")):
            hits = self.call("search_corpus", query="NDA by")["results"]
        self.assertEqual(
            {hit["text"]: hit["document_creator_slug"] for hit in hits},
            {
                "NDA by Ann-Author": "Ann-Author",
                "NDA by Bob-Builder": "Bob-Builder",
            },
        )
        for hit in hits:
            read = self.call(
                "get_document_text",
                document_slug=hit["document_slug"],
                document_creator_slug=hit["document_creator_slug"],
            )
            self.assertEqual(read["text"], hit["text"])

    def test_a_structural_search_hit_names_its_document(self):
        """Structure belongs to a set, and reaches its document through that only."""
        structure = StructuralAnnotationSet.objects.create(content_hash="nda-of-bob")
        Document.objects.filter(pk=self.bob_nda.pk).update(
            structural_annotation_set=structure
        )
        Annotation.objects.create(
            structural_set=structure,
            structural=True,
            raw_text="Governing law",
            annotation_label=self.label,
            creator=self.bob,
        )
        with patch.object(Corpus, "embed_text", side_effect=RuntimeError("offline")):
            [hit] = self.call("search_corpus", query="Governing law")["results"]
        self.assertEqual(
            (hit["document_slug"], hit["document_creator_slug"]),
            ("NDA-2", "Bob-Builder"),
        )

    def test_listing_more_documents_takes_no_more_queries(self):
        def count() -> int:
            with CaptureQueriesContext(connection) as queries:
                self.call("list_documents")
            return len(queries)

        before = count()
        for user in (self.ann, self.bob):
            self.add_document(user, "Side letter")
        self.assertEqual(count(), before)

    def test_every_tool_with_a_document_advertises_its_creator(self):
        for catalogue in (
            server.get_tool_definitions(),
            server.get_scoped_tool_definitions(DEALS),
        ):
            takes_document = set()
            for tool in catalogue:
                properties = tool.input_schema["properties"]
                with self.subTest(tool=tool.name):
                    self.assertEqual(
                        "document_creator_slug" in properties,
                        "document_slug" in properties,
                    )
                    self.assertNotIn(
                        "document_creator_slug", tool.input_schema.get("required", [])
                    )
                if "document_slug" in properties:
                    takes_document.add(tool.name)
            self.assertEqual(takes_document, set(DOCUMENT_TOOLS))


class SearchBlockNameTest(_TwoNDAsFixture, TestCase):
    """Blocks need embeddings to be found, so their naming is tested on its own."""

    def test_a_block_names_its_document_with_and_without_a_lookup(self):
        from opencontractserver.llms.vector_stores.core_relationship_vector_store import (  # noqa: E501
            RelationshipVectorSearchResult,
        )

        block = RelationshipVectorSearchResult(
            relationship=Relationship.objects.get(document=self.bob_nda),
            similarity_score=0.5,
            source_annotation_id=None,
            target_annotation_ids=[],
            block_text="Term",
            label_text="OC_SUBTREE_GROUP",
            document_id=self.bob_nda.pk,
        )
        lookup = {self.bob_nda.pk: ("NDA-2", "NDA", "Bob-Builder")}
        for doc_lookup in (None, lookup):
            hit = format_search_block(block, doc_lookup)
            with self.subTest(doc_lookup=doc_lookup):
                self.assertEqual(hit["document_slug"], "NDA-2")
                self.assertEqual(hit["document_creator_slug"], "Bob-Builder")
                self.assertEqual(hit["document_title"], "NDA")
        # A document that was deleted meanwhile leaves the hit without a name.
        self.assertIsNone(format_search_block(block, {})["document_creator_slug"])


class SharedDocumentSlugServerTest(
    _TwoNDAsFixture, _MCPAsyncRunMixin, TransactionTestCase
):
    """What the handlers of the global server answer, as a client gets it."""

    def tearDown(self):
        self._close_async_db_connections()

    def handle(self, user, method: str, params):
        entry = server.mcp_server.get_request_handler(method)
        assert entry is not None
        context: Any = None  # These handlers do not use it.

        async def run():
            token = server._mcp_user.set(user)
            try:
                return await entry.handler(context, params)
            finally:
                server._mcp_user.reset(token)

        return self._run(run())

    def call(self, user, tool: str, **arguments):
        params = CallToolRequestParams(
            name=tool, arguments={"corpus_slug": "Deals", **arguments}
        )
        return self.handle(user, "tools/call", params)

    def read(self, user, uri: str) -> dict:
        params = ReadResourceRequestParams(uri=uri)
        [content] = self.handle(user, "resources/read", params).contents
        return json.loads(content.text)

    def read_error(self, user, uri: str) -> str:
        with self.assertRaises(MCPError) as caught:
            self.read(user, uri)
        self.assertEqual(caught.exception.error.code, INVALID_PARAMS)
        return caught.exception.error.message

    def test_tool_error_says_how_to_name_each_document(self):
        for tool in DOCUMENT_TOOLS:
            result = self.call(self.rita, tool, document_slug="NDA-2")
            [content] = result.content
            with self.subTest(tool=tool):
                self.assertTrue(result.is_error)
                self.assertIn(f"{ANN_NDA}, {BOB_NDA}", content.text)
                self.assertNotIn("get() returned more than one", content.text)

    def test_the_matches_are_told_to_the_caller_and_not_to_the_log(self):
        """Whoever reads the log need not be able to read the corpus."""
        with self.assertLogs(level="DEBUG") as logs:
            result = self.call(self.rita, "list_annotations", document_slug="NDA-2")
            self.read_error(self.rita, f"document://{DEALS}/NDA-2")
            self.read_error(self.rita, "document://Deals/NDA-2")
        self.assertIn(BOB_NDA, result.content[0].text)
        logged = "\n".join(logs.output)
        self.assertIn("MCP tool list_annotations: the given slug is ambiguous", logged)
        for name in ("NDA-2", "Ann-Author", "Bob-Builder"):
            self.assertNotIn(name, logged)

    def test_resource_uris_name_each_document(self):
        for corpus in (DEALS, "Deals"):
            for address, document in (
                (ANN_NDA, self.ann_nda),
                (BOB_NDA, self.bob_nda),
            ):
                creator = document.creator.slug
                annotation = Annotation.objects.get(document=document)
                with self.subTest(corpus=corpus, address=address):
                    read = self.read(self.rita, f"document://{corpus}/{address}")
                    self.assertEqual(read["full_text"], f"NDA by {creator}")
                    self.assertEqual(read["document_creator_slug"], creator)
                    read = self.read(
                        self.rita, f"annotation://{corpus}/{address}/{annotation.pk}"
                    )
                    self.assertEqual(read["raw_text"], f"NDA by {creator}")

    def test_resource_error_says_how_to_name_each_document(self):
        annotation = Annotation.objects.get(document=self.bob_nda)
        for uri in (
            f"document://{DEALS}/NDA-2",
            f"annotation://{DEALS}/NDA-2/{annotation.pk}",
        ):
            with self.subTest(uri=uri):
                self.assertIn(f"{ANN_NDA}, {BOB_NDA}", self.read_error(self.rita, uri))

    def test_an_annotation_is_not_found_in_the_other_document(self):
        annotation = Annotation.objects.get(document=self.bob_nda)
        error = self.read_error(
            self.rita, f"annotation://{DEALS}/{ANN_NDA}/{annotation.pk}"
        )
        self.assertEqual(error, "Annotation matching query does not exist.")

    @walls_enforced
    def test_no_answer_mentions_a_document_behind_a_wall(self):
        self.screen(self.rita, self.ann_nda)
        listed = self.call(self.rita, "list_documents").content[0].text
        read = self.call(self.rita, "get_document_text", document_slug="NDA-2")
        self.assertFalse(read.is_error)
        text = read.content[0].text
        self.assertEqual(json.loads(text)["text"], "NDA by Bob-Builder")
        for answer in (listed, text):
            self.assertNotIn("Ann-Author", answer)

        def tool_answer(creator: str) -> str:
            result = self.call(
                self.rita,
                "get_document_text",
                document_slug="NDA-2",
                document_creator_slug=creator,
            )
            return result.content[0].text

        self.assertEqual(tool_answer("Ann-Author"), tool_answer("Nobody"))
        self.assertIn("document_creator_slug", tool_answer("Nobody"))
        self.assertEqual(
            self.read_error(self.rita, f"document://{DEALS}/{ANN_NDA}"),
            self.read_error(self.rita, f"document://{DEALS}/Nobody:NDA-2"),
        )

    def test_an_outsider_learns_nothing_about_the_slug(self):
        """Otto gets the answer for a missing corpus, however the document is named."""
        missing = self.read_error(self.otto, "document://Ann-Author/No-such/NDA-2")
        for document in ("NDA-2", ANN_NDA, BOB_NDA, "No-such-NDA"):
            with self.subTest(document=document):
                self.assertEqual(
                    self.read_error(self.otto, f"document://{DEALS}/{document}"),
                    missing,
                )


class SharedDocumentSlugScopedEndpointTest(
    _TwoNDAsFixture, _ScopedEndpointClient, TransactionTestCase
):
    """``/mcp/corpus/Ann-Author/Deals/`` over HTTP, with real tokens."""

    def test_advertised_resources_are_distinct_and_can_be_read_back(self):
        letter = self.add_document(self.bob, "Side letter")
        [(_, listing)] = self.post((self.rita, DEALS, "resources/list", {}))
        uris = [
            resource["uri"]
            for resource in listing["resources"]
            if resource["uri"].startswith("document://")
        ]
        self.assertCountEqual(
            uris,
            [f"document://{DEALS}/{name}" for name in (ANN_NDA, BOB_NDA, letter.slug)],
        )
        answers = self.post(
            *((self.rita, DEALS, "resources/read", {"uri": uri}) for uri in uris)
        )
        self.assertCountEqual(
            [json.loads(a["contents"][0]["text"])["full_text"] for _, a in answers],
            ["NDA by Ann-Author", "NDA by Bob-Builder", "Side letter by Bob-Builder"],
        )

    def test_a_uri_can_leave_out_the_creator_of_the_corpus_only(self):
        """The endpoint names the corpus. It cannot say which document is meant."""
        responses = self.post(
            *(
                (self.rita, DEALS, "resources/read", {"uri": f"document://Deals/{d}"})
                for d in (BOB_NDA, "NDA-2")
            )
        )
        (_, named), (_, ambiguous) = responses
        self.assertEqual(
            json.loads(named["contents"][0]["text"])["full_text"], "NDA by Bob-Builder"
        )
        self.assertIn(f"{ANN_NDA}, {BOB_NDA}", ambiguous["message"])

    def test_tools_take_the_creator_of_the_document(self):
        """``creator_slug`` is that of the corpus, and the endpoint overrides it."""
        for tool in DOCUMENT_TOOLS:
            named = self.call(
                tool, document_slug="NDA-2", document_creator_slug="Bob-Builder"
            )
            alone = self.call(tool, document_slug="NDA-2")
            of_corpus = self.call(
                tool, document_slug="NDA-2", creator_slug="Bob-Builder"
            )
            (_, result), *refused = self.post(
                *((self.rita, DEALS, *call) for call in (named, alone, of_corpus))
            )
            with self.subTest(tool=tool):
                self.assertEqual(
                    self.words_in(tool, self.payload(result)), {"NDA by Bob-Builder"}
                )
                for _, error in refused:
                    self.assertTrue(error["isError"])
                    self.assertIn(f"{ANN_NDA}, {BOB_NDA}", error["content"][0]["text"])

    def test_templates_offer_the_creator_of_the_document(self):
        [(_, answer)] = self.post((self.rita, DEALS, "resources/templates/list", {}))
        named = f"{DEALS}/{{document_creator_slug}}:{{document_slug}}"
        templates = {t["uriTemplate"] for t in answer["resourceTemplates"]}
        self.assertLessEqual(
            {f"document://{named}", f"annotation://{named}/{{annotation_id}}"},
            templates,
        )

"""An MCP client can name one corpus, whoever else uses its slug.

Corpus slugs are unique per creator only. These tests run the MCP surface with two
corpuses that have the slug ``Private-room``: a private one of Olivia's that is
shared with Alice, and a public one that Zed created.
"""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import Mock, patch

import httpx
from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ObjectDoesNotExist
from django.core.files.base import ContentFile
from django.test import (
    SimpleTestCase,
    TestCase,
    TransactionTestCase,
    override_settings,
)
from mcp.types import CallToolRequestParams

from config import telemetry
from config.jwt_auth.shortcuts import get_token
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
    MessageTypeChoices,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.mcp import server, tools
from opencontractserver.mcp.tests.test_mcp import _MCPAsyncRunMixin
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

User = get_user_model()

SHARED_SLUG = "Private-room"
OLIVIA_ROOM = f"Olivia-Owner/{SHARED_SLUG}"
ZED_ROOM = f"Zed-Zebra/{SHARED_SLUG}"
OLIVIA_TEXT = "Olivia keeps the key under the mat."
ZED_TEXT = "Zed left this door open."


@contextmanager
def events_sent_to_posthog() -> Iterator[list[dict]]:
    """Collect every event that would leave this server, as PostHog gets it."""
    events: list[dict] = []
    client = Mock()
    client.capture.side_effect = lambda **event: events.append(event)
    with (
        override_settings(MODE="PRODUCTION", TELEMETRY_ENABLED=True),
        patch.object(telemetry, "_get_posthog_client", return_value=client),
        patch.object(telemetry, "_get_installation_id", return_value="installation"),
    ):
        yield events


def names_in(events: list[dict]) -> list[str]:
    """The slugs of corpuses, documents and people that the events have."""
    sent = json.dumps(events)
    names = (SHARED_SLUG, "House-rules", "Not-there", "Olivia", "Zed", "Alice")
    return [name for name in names if name in sent]


class _SameSlugFixture:
    """Olivia's private corpus and Zed's public one, both ``Private-room``."""

    def create_people_and_olivias_room(self) -> None:
        self.olivia, self.alice, self.zed = (
            User.objects.create_user(username=slug, slug=slug, password="testpass123")
            for slug in ("Olivia-Owner", "Alice-Reader", "Zed-Zebra")
        )
        self.olivia_room = self.create_room(self.olivia, OLIVIA_TEXT, is_public=False)
        for obj in (self.olivia_room, self.thread_of(self.olivia_room)):
            set_permissions_for_obj_to_user(self.alice, obj, [PermissionTypes.READ])

    def create_zeds_room(self) -> None:
        self.zed_room = self.create_room(self.zed, ZED_TEXT, is_public=True)

    def create_room(self, creator, text: str, *, is_public: bool) -> Corpus:
        """A corpus titled "Private room" with one document and one thread."""
        corpus = Corpus.objects.create(
            title="Private room", creator=creator, is_public=is_public
        )
        assert corpus.slug == SHARED_SLUG
        document = Document.objects.create(
            title="House rules",
            creator=creator,
            is_public=is_public,
            txt_extract_file=ContentFile(text.encode(), name="rules.txt"),
        )
        DocumentPath.objects.create(
            document=document,
            corpus=corpus,
            creator=creator,
            path="/rules.txt",
            version_number=1,
            is_current=True,
            is_deleted=False,
        )
        thread = Conversation.objects.create(
            title="Questions",
            creator=creator,
            is_public=is_public,
            conversation_type=ConversationTypeChoices.THREAD,
            chat_with_corpus=corpus,
        )
        ChatMessage.objects.create(
            conversation=thread,
            msg_type=MessageTypeChoices.HUMAN,
            content=text,
            creator=creator,
        )
        return corpus

    @staticmethod
    def thread_of(corpus: Corpus) -> Conversation:
        return Conversation.objects.get(chat_with_corpus=corpus)


class CorpusAddressURITest(SimpleTestCase):
    """Resource URIs accept a corpus with and without its creator."""

    def test_both_forms_of_every_uri(self):
        parse = server.URIParser
        for corpus in ("jane/leases", "leases"):
            with self.subTest(corpus=corpus):
                self.assertEqual(parse.parse_corpus(f"corpus://{corpus}"), corpus)
                self.assertEqual(
                    parse.parse_document(f"document://{corpus}/form-7"),
                    (corpus, "form-7"),
                )
                self.assertEqual(
                    parse.parse_annotation(f"annotation://{corpus}/form-7/12"),
                    (corpus, "form-7", 12),
                )
                self.assertEqual(
                    parse.parse_thread(f"thread://{corpus}/threads/5"), (corpus, 5)
                )

    def test_extra_segment_is_rejected(self):
        parse = server.URIParser
        self.assertIsNone(parse.parse_corpus("corpus://a/jane/leases"))
        self.assertIsNone(parse.parse_document("document://a/jane/leases/form-7"))


class SameSlugToolsTest(_SameSlugFixture, TestCase):
    """The global tools with a creator, without one, and for a hidden corpus."""

    def setUp(self):
        self.create_people_and_olivias_room()
        self.create_zeds_room()

    def read_calls(self, corpus: Corpus) -> dict[str, dict]:
        """Arguments for each global read tool, apart from those naming the corpus."""
        return {
            "get_corpus_memory": {},
            "get_my_corpus_notes": {},
            "list_documents": {},
            "get_document_text": {"document_slug": "House-rules"},
            "list_annotations": {"document_slug": "House-rules"},
            "list_relationships": {},
            "search_corpus": {"query": "key"},
            "list_threads": {},
            "get_thread_messages": {"thread_id": self.thread_of(corpus).id},
        }

    def test_listed_slugs_name_each_corpus_to_every_tool(self):
        listing = tools.list_public_corpuses(user=self.alice)
        rooms = {
            c["creator_slug"]: c
            for c in listing["corpuses"]
            if c["slug"] == SHARED_SLUG
        }
        self.assertEqual(set(rooms), {"Olivia-Owner", "Zed-Zebra"})

        for corpus, creator_slug, text in (
            (self.olivia_room, "Olivia-Owner", OLIVIA_TEXT),
            (self.zed_room, "Zed-Zebra", ZED_TEXT),
        ):
            name = {
                "corpus_slug": rooms[creator_slug]["slug"],
                "creator_slug": rooms[creator_slug]["creator_slug"],
            }
            results = {}
            for tool, arguments in self.read_calls(corpus).items():
                with self.subTest(creator=creator_slug, tool=tool):
                    results[tool] = getattr(tools, tool)(
                        **name, **arguments, user=self.alice
                    )
            self.assertEqual(results["get_document_text"]["text"], text)
            self.assertEqual(
                [m["content"] for m in results["get_thread_messages"]["messages"]],
                [text],
            )
            self.assertEqual(
                [t["id"] for t in results["list_threads"]["threads"]],
                [str(self.thread_of(corpus).id)],
            )

    def test_every_tool_with_a_corpus_advertises_creator_slug(self):
        for tool in server.get_tool_definitions():
            properties = tool.input_schema["properties"]
            with self.subTest(tool=tool.name):
                self.assertEqual(
                    "creator_slug" in properties, "corpus_slug" in properties
                )
                self.assertNotIn("creator_slug", tool.input_schema.get("required", []))

    def test_slug_alone_is_refused_when_it_matches_both(self):
        calls = {
            **self.read_calls(self.olivia_room),
            "create_thread_message": {
                "thread_id": self.thread_of(self.olivia_room).id,
                "content": "Hello",
            },
        }
        for tool, arguments in calls.items():
            with (
                self.subTest(tool=tool),
                self.assertRaises(Corpus.MultipleObjectsReturned),
            ):
                getattr(tools, tool)(
                    corpus_slug=SHARED_SLUG, **arguments, user=self.alice
                )

    def test_slug_alone_still_works_when_it_matches_one(self):
        """Zed can read only their own corpus, so nothing changes for them."""
        result = tools.get_document_text(
            corpus_slug=SHARED_SLUG, document_slug="House-rules", user=self.zed
        )
        self.assertEqual(result["text"], ZED_TEXT)

    def test_message_is_posted_in_the_named_corpus(self):
        thread = self.thread_of(self.olivia_room)
        result = tools.create_thread_message(
            corpus_slug=SHARED_SLUG,
            creator_slug="Olivia-Owner",
            thread_id=thread.id,
            content="May I borrow the key?",
            user=self.alice,
        )
        self.assertEqual(
            ChatMessage.objects.get(id=result["id"]).conversation_id, thread.id
        )
        # The same thread is not reachable through the other corpus.
        with self.assertRaises(Conversation.DoesNotExist):
            tools.create_thread_message(
                corpus_slug=SHARED_SLUG,
                creator_slug="Zed-Zebra",
                thread_id=thread.id,
                content="May I borrow the key?",
                user=self.alice,
            )


class SameSlugErrorsTest(_SameSlugFixture, _MCPAsyncRunMixin, TransactionTestCase):
    """What the global server tells a client about a corpus it cannot resolve."""

    def setUp(self):
        self.create_people_and_olivias_room()
        self.create_zeds_room()

    def tearDown(self):
        self._close_async_db_connections()

    def as_user(self, user, handler, *args):
        async def run():
            token = server._mcp_user.set(user)
            try:
                return await handler(*args)
            finally:
                server._mcp_user.reset(token)

        return self._run(run())

    def tool_error(self, user, **name) -> str:
        content = self.as_user(user, server.call_tool_handler, "list_documents", name)
        return json.loads(content[0].text)["error"]

    def test_ambiguous_slug_error_says_how_to_name_each_corpus(self):
        entry = server.mcp_server.get_request_handler("tools/call")
        assert entry is not None
        call = CallToolRequestParams(
            name="list_documents", arguments={"corpus_slug": SHARED_SLUG}
        )
        result = self.as_user(self.alice, entry.handler, None, call)
        self.assertTrue(result.is_error)
        # The tools take the creator as an argument of its own.
        self.assertIn(
            "Name the creator too, by their creator_slug.", result.content[0].text
        )
        self.assertIn(
            f"creator_slug/corpus_slug: {OLIVIA_ROOM}, {ZED_ROOM}",
            result.content[0].text,
        )

    def test_hidden_corpus_looks_like_a_missing_one(self):
        """Zed cannot read Olivia's corpus. No answer may say that it exists."""
        hidden = self.tool_error(
            self.zed, corpus_slug=SHARED_SLUG, creator_slug="Olivia-Owner"
        )
        for missing in (
            {"corpus_slug": SHARED_SLUG, "creator_slug": "Nobody"},
            {"corpus_slug": "No-such-room", "creator_slug": "Olivia-Owner"},
            {"corpus_slug": "No-such-room"},
        ):
            with self.subTest(**missing):
                self.assertEqual(self.tool_error(self.zed, **missing), hidden)

    def test_resource_uris(self):
        thread_id = self.thread_of(self.olivia_room).id

        def read(user, uri):
            return json.loads(self.as_user(user, server.read_resource_handler, uri))

        corpus = read(self.alice, f"corpus://{OLIVIA_ROOM}")
        self.assertEqual(
            (corpus["slug"], corpus["creator_slug"]), (SHARED_SLUG, "Olivia-Owner")
        )
        document = read(self.alice, f"document://{OLIVIA_ROOM}/House-rules")
        self.assertEqual(document["full_text"], OLIVIA_TEXT)
        self.assertEqual(document["corpus_creator_slug"], "Olivia-Owner")
        thread = read(self.alice, f"thread://{OLIVIA_ROOM}/threads/{thread_id}")
        self.assertEqual(thread["id"], str(thread_id))
        self.assertEqual(
            read(self.alice, f"document://{ZED_ROOM}/House-rules")["full_text"],
            ZED_TEXT,
        )

        with self.assertRaises(Corpus.MultipleObjectsReturned):
            read(self.alice, f"document://{SHARED_SLUG}/House-rules")
        self.assertEqual(
            read(self.zed, f"document://{SHARED_SLUG}/House-rules")["full_text"],
            ZED_TEXT,
        )

        messages = set()
        for uri in (f"corpus://{OLIVIA_ROOM}", "corpus://Nobody/Private-room"):
            with self.assertRaises(ObjectDoesNotExist) as caught:
                read(self.zed, uri)
            messages.add(str(caught.exception))
        self.assertEqual(len(messages), 1, messages)

    def test_usage_statistics_name_nothing_that_was_read(self):
        """Slugs are made from titles, which can name a client or a matter."""
        thread = self.thread_of(self.olivia_room)
        with events_sent_to_posthog() as events:
            for uri in (
                f"corpus://{OLIVIA_ROOM}",
                f"document://{OLIVIA_ROOM}/House-rules",
                f"thread://{OLIVIA_ROOM}/threads/{thread.pk}",
            ):
                self.as_user(self.alice, server.read_resource_handler, uri)
            for uri in (
                f"document://{OLIVIA_ROOM}/Not-there",
                f"annotation://{OLIVIA_ROOM}/House-rules/0",
            ):
                with self.assertRaises(ObjectDoesNotExist):
                    self.as_user(self.alice, server.read_resource_handler, uri)
        self.assertEqual(
            [
                (event["properties"]["resource_type"], event["properties"]["success"])
                for event in events
            ],
            [
                ("corpus", True),
                ("document", True),
                ("thread", True),
                ("document", False),
                ("annotation", False),
            ],
        )
        self.assertEqual(names_in(events), [])

    def test_usage_statistics_name_nothing_a_tool_was_given(self):
        """Also when the call fails, is malformed or names an unknown tool."""
        entry = server.mcp_server.get_request_handler("tools/call")
        assert entry is not None
        document = {"corpus_slug": ZED_ROOM, "document_slug": "House-rules"}
        calls = (
            ("get_document_text", {**document, "corpus_slug": SHARED_SLUG}, None),
            ("get_document_text", document, "DoesNotExist"),
            ("list_documents", {**document, "limit": "ten"}, "InputValidationError"),
            ("no_such_tool", document, "UnknownTool"),
        )
        with events_sent_to_posthog() as events:
            for name, arguments, _ in calls:
                call = CallToolRequestParams(name=name, arguments=arguments)
                self.as_user(self.zed, entry.handler, None, call)
        self.assertEqual(
            [
                (
                    event["properties"]["tool_name"],
                    event["properties"].get("error_type"),
                )
                for event in events
            ],
            [(name, error_type) for name, _, error_type in calls],
        )
        self.assertEqual(names_in(events), [])


class SameSlugScopedEndpointTest(
    _SameSlugFixture, _MCPAsyncRunMixin, TransactionTestCase
):
    """``/mcp/corpus/...`` over HTTP, with real tokens and real scoped servers."""

    def setUp(self):
        self.create_people_and_olivias_room()

    def tearDown(self):
        self._close_async_db_connections()

    # ------------------------------------------------------------------ helpers

    def post(self, *requests) -> list[tuple[int, dict]]:
        """Send ``(user, address, method, params)`` requests to one MCP app.

        Returns the HTTP status and the JSON body (or JSON-RPC answer) of each. The
        caches are fresh, because a session manager is bound to its event loop.
        """

        async def run():
            sessions = server.TTLLRUCache(maxsize=5, ttl_seconds=60)
            lifespans = server.TTLLRUCache(maxsize=5, ttl_seconds=60)
            with (
                patch.object(server, "_scoped_session_managers", sessions),
                patch.object(server, "_scoped_lifespan_managers", lifespans),
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=server.mcp_asgi_app),
                    base_url="http://testserver",
                    headers={"accept": "application/json, text/event-stream"},
                ) as http:
                    try:
                        return [await self._post_one(http, *r) for r in requests]
                    finally:
                        for lifespan, _ in list(lifespans._cache.values()):
                            await lifespan.shutdown()

        return self._run(run())

    @staticmethod
    async def _post_one(http, user, address, method, params) -> tuple[int, dict]:
        token = user and await sync_to_async(get_token)(user)
        response = await http.post(
            f"/mcp/corpus/{address}/",
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            headers={"authorization": f"Bearer {token}"} if token else {},
        )
        if response.status_code != 200:
            return response.status_code, response.json()
        [event] = [
            line.removeprefix("data:")
            for line in response.text.split("\n")
            if line.startswith("data:")
        ]
        message = json.loads(event)
        return response.status_code, message.get("result") or message["error"]

    @staticmethod
    def call(tool: str, **arguments) -> tuple[str, dict]:
        return "tools/call", {"name": tool, "arguments": arguments}

    @staticmethod
    def payload(result: dict) -> dict:
        return json.loads(result["content"][0]["text"])

    # -------------------------------------------------------------------- tests

    def test_another_users_corpus_does_not_disturb_the_link(self):
        """The reported failure: Zed creates "Private room" after Alice has a link."""
        info = self.call("get_corpus_info")
        [(_, before)] = self.post((self.alice, SHARED_SLUG, *info))
        self.assertEqual(self.payload(before)["creator_slug"], "Olivia-Owner")

        self.create_zeds_room()

        read = self.call("get_document_text", document_slug="House-rules")
        (qualified, _), (bare, error) = responses = self.post(
            (self.alice, OLIVIA_ROOM, *read), (self.alice, SHARED_SLUG, *read)
        )
        self.assertEqual((qualified, bare), (200, 409))
        self.assertEqual(self.payload(responses[0][1])["text"], OLIVIA_TEXT)
        self.assertIn(OLIVIA_ROOM, error["error"])
        self.assertIn(ZED_ROOM, error["error"])
        self.assertIn("/mcp/corpus/{creator_slug}/{corpus_slug}/", error["hint"])

    def test_each_corpus_has_its_own_server(self):
        """One process serves both corpuses, to callers who read different ones."""
        self.create_zeds_room()
        read = self.call("get_document_text", document_slug="House-rules")
        created = []
        build = server.create_scoped_mcp_server

        def record_and_build(address):
            created.append(address)
            return build(address)

        with patch.object(server, "create_scoped_mcp_server", record_and_build):
            responses = self.post(
                (self.alice, OLIVIA_ROOM, *read),
                (None, SHARED_SLUG, *read),
                (self.alice, ZED_ROOM, *read),
                (self.alice, OLIVIA_ROOM, *read),
            )
        self.assertEqual(
            [self.payload(result)["text"] for _, result in responses],
            [OLIVIA_TEXT, ZED_TEXT, ZED_TEXT, OLIVIA_TEXT],
        )
        # A link without the creator shares the server of the corpus it leads to.
        self.assertEqual(created, [OLIVIA_ROOM, ZED_ROOM])

    def test_link_with_creator_never_leads_to_another_corpus(self):
        """Without access to Olivia's corpus, her link is a 404, not Zed's corpus."""
        self.create_zeds_room()
        info = self.call("get_corpus_info")
        responses = self.post(
            (None, OLIVIA_ROOM, *info),
            (self.zed, OLIVIA_ROOM, *info),
            (self.zed, f"Nobody/{SHARED_SLUG}", *info),
            (self.zed, "Olivia-Owner/No-such-room", *info),
        )
        self.assertEqual([status for status, _ in responses], [404] * 4)
        # Apart from the requested address, the answers are the same whether or
        # not the corpus exists.
        asked = [
            OLIVIA_ROOM,
            OLIVIA_ROOM,
            f"Nobody/{SHARED_SLUG}",
            "Olivia-Owner/No-such-room",
        ]
        bodies = {
            json.dumps(body).replace(address, "ADDRESS")
            for (_, body), address in zip(responses, asked)
        }
        self.assertEqual(len(bodies), 1, bodies)

    def test_slug_alone_does_not_reveal_a_hidden_corpus(self):
        """Zed's own link keeps working and never mentions Olivia's corpus."""
        self.create_zeds_room()
        [(status, result)] = self.post(
            (self.zed, SHARED_SLUG, *self.call("get_corpus_info"))
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.payload(result)["creator_slug"], "Zed-Zebra")
        self.assertNotIn("Olivia", json.dumps(result))

    def test_client_cannot_choose_another_corpus(self):
        self.create_zeds_room()
        read = self.call(
            "get_document_text",
            document_slug="House-rules",
            corpus_slug=SHARED_SLUG,
            creator_slug="Olivia-Owner",
        )
        [(_, result)] = self.post((self.alice, ZED_ROOM, *read))
        self.assertEqual(self.payload(result)["text"], ZED_TEXT)

    def test_advertised_resources_can_be_read_back(self):
        self.create_zeds_room()
        [(_, listing)] = self.post((self.alice, OLIVIA_ROOM, "resources/list", {}))
        uris = [r["uri"] for r in listing["resources"]]
        self.assertEqual(
            uris,
            [
                f"corpus://{OLIVIA_ROOM}",
                f"document://{OLIVIA_ROOM}/House-rules",
                f"thread://{OLIVIA_ROOM}/threads/{self.thread_of(self.olivia_room).id}",
            ],
        )
        responses = self.post(
            *((self.alice, OLIVIA_ROOM, "resources/read", {"uri": u}) for u in uris)
        )
        document = json.loads(responses[1][1]["contents"][0]["text"])
        self.assertEqual(document["full_text"], OLIVIA_TEXT)

    def test_endpoint_reads_only_resources_of_its_corpus(self):
        """Alice can read both corpuses, but each endpoint serves one of them."""
        self.create_zeds_room()

        def read(endpoint, corpus):
            uri = {"uri": f"document://{corpus}/House-rules"}
            [(_, answer)] = self.post((self.alice, endpoint, "resources/read", uri))
            return answer

        # Without a creator, a URI means the corpus of the endpoint.
        for endpoint, text in ((OLIVIA_ROOM, OLIVIA_TEXT), (ZED_ROOM, ZED_TEXT)):
            with self.subTest(endpoint=endpoint):
                [content] = read(endpoint, SHARED_SLUG)["contents"]
                self.assertEqual(json.loads(content["text"])["full_text"], text)
        self.assertIn(
            f"not a resource of '{OLIVIA_ROOM}'", read(OLIVIA_ROOM, ZED_ROOM)["message"]
        )

    def test_slug_alone_means_the_callers_own_corpus(self):
        """Zed's public corpus does not get in the way of Olivia's own link."""
        self.create_zeds_room()
        info = self.call("get_corpus_info")
        responses = self.post(
            (self.olivia, SHARED_SLUG, *info), (self.olivia, ZED_ROOM, *info)
        )
        self.assertEqual(
            [self.payload(result)["creator_slug"] for _, result in responses],
            ["Olivia-Owner", "Zed-Zebra"],
        )

    def test_usage_statistics_name_nothing_the_request_was_about(self):
        read = self.call("get_document_text", document_slug="House-rules")
        missing = self.call("get_document_text", document_slug="Not-there")
        malformed = self.call("get_document_text", document_slug=["House-rules"])
        with events_sent_to_posthog() as events:
            self.post(
                (self.alice, OLIVIA_ROOM, *read),
                (self.alice, OLIVIA_ROOM, *missing),
                (self.alice, SHARED_SLUG, *malformed),
            )
        requests = [e for e in events if e["event"] == "opencontracts.mcp_request"]
        tool_calls = [e for e in events if e["event"] == "opencontracts.mcp_tool_call"]
        self.assertEqual(
            [e["properties"]["endpoint"] for e in requests], ["/mcp/corpus"] * 3
        )
        self.assertEqual(
            [e["properties"].get("error_type") for e in tool_calls],
            [None, "DoesNotExist", "InputValidationError"],
        )
        self.assertEqual(len(events), 6)
        self.assertEqual(names_in(events), [])


class ScopedResourceListingTest(_SameSlugFixture, TestCase):
    def test_hidden_corpus_lists_nothing(self):
        self.create_people_and_olivias_room()
        for user in (None, AnonymousUser(), self.zed):
            self.assertEqual(
                server.get_scoped_resource_definitions(OLIVIA_ROOM, user=user), []
            )

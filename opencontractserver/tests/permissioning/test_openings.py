"""What the audit trail says about somebody who opens a document or a corpus.

``test_refused_reads.py`` is about those who ask for one and cannot read it.
"""

import asyncio
from collections.abc import Callable
from typing import Any, ClassVar
from unittest.mock import patch

from asgiref.sync import async_to_sync
from celery import shared_task
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient
from walls.models import AuditEvent

from config.websocket.auth_handshake import AuthHandshakeMixin
from opencontractserver.annotations.models import Annotation
from opencontractserver.constants.permissioning import OPENED, READ_REFUSED
from opencontractserver.conversations.models import Conversation
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import CorpusService
from opencontractserver.documents.models import Document
from opencontractserver.mcp import server as mcp
from opencontractserver.shared import openings
from opencontractserver.shared.audit_actor import (
    ACTOR_HEADER,
    acting_as,
    coming_by,
)
from opencontractserver.shared.refusals import (
    Refusals,
    _storing,
    stored_afterwards,
    stored_in_the_background,
    writing,
)
from opencontractserver.shared.services import BaseService
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.websocket_communicator import WebsocketCommunicator
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import AutomationCredential
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)

User = get_user_model()


@override_settings(AUDIT_OPENS=True)
class OpeningCase(TestCase):
    owner: ClassVar[Any]
    reader: ClassVar[Any]
    corpus: ClassVar[Corpus]
    document: ClassVar[Document]
    variables: ClassVar[dict[str, str]]

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user("opening-owner")
        cls.reader = User.objects.create_user("opening-reader")
        cls.corpus = Corpus.objects.create(title="Deals", creator=cls.owner)
        cls.document = cls.corpus.add_document(
            document=Document.objects.create(
                title="Lease",
                creator=cls.owner,
                pdf_file=ContentFile(b"%PDF-1.4", name="lease.pdf"),
            ),
            user=cls.owner,
        )[0]
        grant(cls.reader, cls.corpus, [P.READ])
        cls.variables = {
            "corpus": to_global_id("CorpusType", cls.corpus.pk),
            "document": to_global_id("DocumentType", cls.document.pk),
        }

    def setUp(self):
        cache.clear()

    def opened(self, call: Callable[[], Any], by: Any = None) -> list[tuple[str, str]]:
        """(object, way in) of what a request by this person leaves."""
        AuditEvent.objects.all().delete()
        refusals = Refusals()
        with acting_as(by or self.reader), refusals.collecting():
            call()
            self.assertFalse(AuditEvent.objects.filter(action=OPENED).exists())
        refusals.store()
        return self.trail()

    def trail(self) -> list[tuple[str, str]]:
        names = {
            ("document", str(self.document.pk)): "document",
            ("corpus", str(self.corpus.pk)): "corpus",
        }
        rows = AuditEvent.objects.filter(action=OPENED).order_by("pk")
        return [
            (names[model, pk], via or "")
            for model, pk, via in rows.values_list(
                "content_type__model", "object_pk", "detail__via"
            )
        ]

    def query(
        self, text: str, by: Any = None, *, keep: bool = False, **more: Any
    ) -> list[tuple[str, str]]:
        """``text`` is a query for ``$corpus`` and ``$document``. With ``keep`` it comes
        right after the one before."""
        if not keep:
            cache.clear()
        given = {**self.variables, **more}
        used = {name: value for name, value in given.items() if f"${name}" in text}
        types = ", ".join(
            f"${name}: {'ID!' if name in self.variables else 'String!'}"
            for name in used
        )
        person = by or self.reader
        operation = f"query {f'({types})' if types else ''} {{ {text} }}"
        return self.opened(lambda: execute_as(person, operation, **used), person)


class WaysInTests(OpeningCase):
    def test_who_opened_what_and_when(self):
        with coming_by("http", "GET /x"):
            self.opened(
                lambda: BaseService.get_or_none(Corpus, self.corpus.pk, self.reader)
            )
        event = AuditEvent.objects.get(action=OPENED)
        self.assertEqual(
            (event.actor, event.actor_repr, event.permission, event.detail),
            (self.reader, str(self.reader), "read_corpus", {"via": "http GET /x"}),
        )
        self.assertIsNotNone(event.created_at)

    def test_by_id(self):
        for text, expected in (
            ("corpus(id: $corpus) { id }", {"corpus"}),
            # Without a grant of its own it opens in its corpus only.
            ("document(id: $document) { id }", set()),
            (
                "document(id: $document, corpusId: $corpus) { id }",
                {"corpus", "document"},
            ),
            (
                "pageAnnotations(documentId: $document, corpusId: $corpus)"
                " { pdfPageInfo { currentPage } }",
                {"corpus", "document"},
            ),
        ):
            with self.subTest(text):
                name = text.partition("(")[0]
                found = self.query(text)
                self.assertEqual(
                    set(found), {(row, f"graphql {name}") for row in expected}
                )

    def test_by_address(self):
        address = {
            "owner": self.owner.slug,
            "slug": self.corpus.slug,
            "name": self.document.slug,
        }
        corpus = self.query(
            "corpusBySlugs(userSlug: $owner, corpusSlug: $slug) { id }", **address
        )
        self.assertEqual(corpus, [("corpus", "graphql corpusBySlugs")])
        field = "documentInCorpusBySlugs"
        both = self.query(
            f"{field}(userSlug: $owner, corpusSlug: $slug, documentSlug: $name) {{ id }}",
            **address,
        )
        self.assertEqual(
            both, [("document", f"graphql {field}"), ("corpus", f"graphql {field}")]
        )
        alone = self.query(
            "documentBySlugs(userSlug: $owner, documentSlug: $name) { id }",
            by=self.owner,
            **address,
        )
        self.assertEqual(alone, [("document", "graphql documentBySlugs")])
        with self.subTest("as MCP and the tools look it up"):
            cache.clear()
            found = self.opened(
                lambda: CorpusService.get_by_slug(
                    self.reader, str(self.corpus.slug), self.owner.slug
                )
            )
            self.assertEqual(found, [("corpus", "")])

    def test_a_list_opens_nothing_but_the_files_it_links_to(self):
        for fields, expected in (("title icon", []), ("pdfFile", ["document"])):
            with self.subTest(fields):
                found = self.query(
                    "documents(inCorpusWithId: $within) "
                    f"{{ edges {{ node {{ {fields} }} }} }}",
                    within=self.variables["corpus"],
                )
                self.assertEqual(found, [(row, "list documents") for row in expected])
                # It is not that somebody has opened one of them.
                alone = "document(id: $document, corpusId: $corpus) { id pdfFile }"
                after = self.query(alone, keep=True)
                self.assertIn(("document", "graphql document"), after)

    def test_a_document_and_its_file_leave_one_entry(self):
        address = {
            "owner": self.owner.slug,
            "slug": self.corpus.slug,
            "name": self.document.slug,
        }
        found = self.query(
            "mine: documentInCorpusBySlugs(userSlug: $owner, corpusSlug: $slug, "
            "documentSlug: $name) { id ... on DocumentType { pdfFile } }",
            **address,
        )
        field = "graphql documentInCorpusBySlugs"
        self.assertEqual(found, [("document", field), ("corpus", field)])

    def test_over_rest(self):
        """The whole way through the server, which stores it when the answer is out."""
        client = APIClient()
        client.force_authenticate(self.reader)
        path = f"/api/readiness/documents/{self.document.pk}/"
        response = client.get(path, {"corpus": self.corpus.pk})
        self.assertEqual(response.status_code, 200)
        via = f"http GET {path}"
        self.assertEqual(self.trail(), [("document", via), ("corpus", via)])

    def test_over_mcp(self):
        call = async_to_sync(mcp._call_tool)
        address = {"corpus_slug": self.corpus.slug, "creator_slug": self.owner.slug}
        for name, more, expected in (
            ("list_documents", {}, {"corpus"}),
            (
                "get_document_text",
                {"document_slug": self.document.slug},
                {"corpus", "document"},
            ),
        ):
            with self.subTest(name):
                cache.clear()
                found = self.opened(
                    lambda: call(
                        name,
                        mcp.TOOL_HANDLERS[name],
                        user=self.reader,
                        **address,
                        **more,
                    )
                )
                self.assertEqual(set(found), {(row, f"mcp {name}") for row in expected})


@override_settings(AUDIT_OPENS=True)
class ProgramTests(TransactionTestCase):
    """Work that no HTTP request is around."""

    def setUp(self):
        cache.clear()
        self.reader = User.objects.create_user("opening-reader")
        self.corpus = Corpus.objects.create(title="Deals", creator=self.reader)
        AuditEvent.objects.all().delete()

    def look(self):
        return BaseService.get_or_none(Corpus, self.corpus.pk, self.reader)

    def trail(self):
        rows = AuditEvent.objects.filter(action=OPENED)
        return list(rows.values_list("actor", "object_pk", "detail__via"))

    def test_a_message_over_a_socket(self):
        async def receive():
            with acting_as(self.reader), coming_by("socket", "Chat"):
                async with stored_afterwards():
                    await database_sync_to_async(self.look)()

        async_to_sync(receive)()
        self.assertEqual(
            self.trail(), [(self.reader.pk, str(self.corpus.pk), "socket Chat")]
        )

    def test_a_socket_answers_before_it_stores(self):
        """Also what the check before each message looked up."""
        order = []

        class Chat(AuthHandshakeMixin, AsyncWebsocketConsumer):
            async def connect(chat):
                await chat.accept_with_auth()

            async def _validate_resource_permissions(chat, user):
                return await database_sync_to_async(self.look)() is not None

            async def receive(chat, text_data=None, bytes_data=None):
                order.append("answer")

        store = openings.Openings.store

        def note(kept):
            if kept:
                order.append("store")
            store(kept)

        async def talk():
            chat = WebsocketCommunicator(Chat.as_asgi(), "/")
            chat.scope["user"] = self.reader
            await chat.connect()
            await chat.send_to(text_data="{}")
            await chat.disconnect()

        with patch.object(openings.Openings, "store", note):
            async_to_sync(talk)()
        self.assertEqual(order[:2], ["answer", "store"])
        self.assertEqual(
            self.trail(), [(self.reader.pk, str(self.corpus.pk), "socket Chat")]
        )

    def test_work_that_outlives_its_request(self):
        async def call():
            with acting_as(self.reader), coming_by("mcp", "list_documents"):
                async with stored_in_the_background():
                    await database_sync_to_async(self.look)()
            await asyncio.gather(*_storing)

        async_to_sync(call)()
        self.assertEqual(
            self.trail(), [(self.reader.pk, str(self.corpus.pk), "mcp list_documents")]
        )

    def test_a_task_opens_for_whoever_queued_it(self):
        @shared_task(name="look-at-a-corpus")
        def task():
            self.look()

        with acting_as(self.reader):
            task.apply(headers={ACTOR_HEADER: self.reader.pk}).get()
        self.assertEqual(
            [row[:2] for row in self.trail()], [(self.reader.pk, str(self.corpus.pk))]
        )


class WhatCountsTests(OpeningCase):
    def look(self) -> Any:
        return BaseService.get_or_none(Corpus, self.corpus.pk, self.reader)

    def test_it_is_off_by_default(self):
        from config.settings import base

        self.assertIs(base.AUDIT_OPENS, False)
        with override_settings(AUDIT_OPENS=False):
            self.assertEqual(self.opened(self.look), [])
        self.assertEqual(self.opened(self.look), [("corpus", "")])

    def test_either_opened_or_refused(self):
        stranger = User.objects.create_user("opening-stranger")
        for person, action in ((self.reader, OPENED), (stranger, READ_REFUSED)):
            with self.subTest(person=person):
                cache.clear()
                self.opened(
                    lambda: BaseService.get_or_none(Corpus, self.corpus.pk, person),
                    person,
                )
                event = AuditEvent.objects.get()
                self.assertEqual((event.actor, event.action), (person, action))

    def test_an_id_is_recorded_as_the_database_has_it(self):
        for before, after in (("00", ""), (" +", "\n"), ("0" * 300, "")):
            pk = f"{before}{self.corpus.pk}{after}"
            with self.subTest(pk[:9]):
                cache.clear()

                def look():
                    BaseService.get_or_none(Document, self.document.pk, self.owner)
                    self.assertTrue(BaseService.is_readable(Corpus, pk, self.owner))

                self.assertEqual(
                    self.opened(look, self.owner), [("document", ""), ("corpus", "")]
                )
                self.assertEqual(self.opened(look, self.owner), [])

    def test_an_id_with_zeros_in_bulk_annotations(self):
        Annotation.objects.create(
            raw_text="Rent",
            corpus=self.corpus,
            document=self.document,
            creator=self.owner,
        )
        found = self.query(
            "bulkDocAnnotationsInCorpus(corpusId: $corpus, documentId: $document)"
            " { id }",
            corpus=to_global_id("CorpusType", f"00{self.corpus.pk}"),
        )
        self.assertEqual({row for row, _ in found}, {"corpus", "document"})

    def test_what_an_api_key_opens(self):
        """Its entries say which key it was, also right after its person was there."""
        key = AutomationCredential.objects.create(user=self.reader, name="Nightly")
        program = User.objects.get(pk=self.reader.pk)
        program.automation_credential = key
        self.assertEqual(self.opened(self.look), [("corpus", "")])
        self.assertEqual(self.opened(self.look, program), [("corpus", "")])
        event = AuditEvent.objects.get(action=OPENED)
        self.assertEqual(event.actor, self.reader)
        self.assertEqual(
            event.detail, {"api_key_id": str(key.pk), "api_key": "Nightly"}
        )
        with self.subTest("and what it is refused"):
            hidden = Corpus.objects.create(title="Theirs", creator=self.owner)
            self.opened(
                lambda: BaseService.get_or_none(Corpus, hidden.pk, program), program
            )
            event = AuditEvent.objects.get(action=READ_REFUSED)
            self.assertEqual(event.detail["api_key"], "Nightly")

    def test_one_entry_an_hour_for_each_way_in(self):
        for via, expected in (
            ("graphql corpus", 1),
            ("graphql corpusStats", 0),
            ("agent list_documents", 1),
            ("agent ask_document", 0),
        ):
            with self.subTest(via), coming_by(*via.split()):
                self.assertEqual(len(self.opened(self.look)), expected)
        cache.clear()
        self.assertEqual(len(self.opened(self.look)), 1)

    def test_what_nobody_asked_for(self):
        def for_the_application():
            BaseService.get_or_none(Corpus, self.corpus.pk, self.reader, attempt=False)
            # Somebody else than the person behind the request, and a visitor.
            BaseService.get_or_none(Corpus, self.corpus.pk, self.owner)
            BaseService.is_readable(Corpus, self.corpus.pk, AnonymousUser())
            BaseService.user_has(self.corpus, self.reader, P.READ)
            BaseService.filter_visible(Corpus, self.reader).first()

        self.assertEqual(self.opened(for_the_application), [])

    def test_other_rows_leave_none(self):
        thread = Conversation.objects.create(
            title="Rent", chat_with_corpus=self.corpus, creator=self.reader
        )
        self.assertEqual(
            self.opened(
                lambda: BaseService.get_or_none(Conversation, thread.pk, self.reader)
            ),
            [],
        )

    def test_a_write_that_is_refused_shows_nothing(self):
        def write(is_refused):
            with writing() as attempt:
                self.look()
                attempt.is_refused = is_refused

        self.assertEqual(self.opened(lambda: write(True)), [])
        self.assertEqual(self.opened(lambda: write(False)), [("corpus", "")])

    def test_a_script_leaves_none(self):
        AuditEvent.objects.all().delete()
        with acting_as(self.reader):
            self.look()
        self.assertEqual(self.trail(), [])


class CostTests(OpeningCase):
    def test_the_answer_waits_for_nothing(self):
        """The same queries with and without it, and the entries in one more at the end."""

        def cost(enabled):
            cache.clear()
            refusals = Refusals()
            with override_settings(AUDIT_OPENS=enabled), acting_as(self.reader):
                with refusals.collecting(), CaptureQueriesContext(connection) as asked:
                    for row in (self.corpus, self.document):
                        BaseService.get_or_none(type(row), row.pk, self.reader)
            with CaptureQueriesContext(connection) as later:
                refusals.store()
            return len(asked), len(later)

        cost(True)  # Fills the caches of content types and permissions.
        answer, _ = cost(False)
        with_entries, later = cost(True)
        self.assertEqual(with_entries, answer)
        self.assertGreater(later, 0)

    def test_many_documents_take_one_insert(self):
        documents = Document.objects.bulk_create(
            Document(title=f"D{n}", slug=f"d{n}", creator=self.owner) for n in range(30)
        )
        refusals = Refusals()
        with acting_as(self.owner), refusals.collecting():
            BaseService.get_all_or_none(
                Document, [row.pk for row in documents], self.owner, P.READ
            )
        with CaptureQueriesContext(connection) as later:
            refusals.store()
        self.assertEqual(AuditEvent.objects.filter(action=OPENED).count(), 30)
        inserts = [each for each in later if each["sql"].startswith("INSERT")]
        self.assertEqual(len(inserts), 1)

    def test_an_entry_that_cannot_be_stored_is_tried_again(self):
        with patch.object(
            openings.Openings, "_write", side_effect=RuntimeError("full")
        ), self.assertLogs(openings.logger, "ERROR"):
            self.assertEqual(self.opened(self.look), [])
        self.assertEqual(self.opened(self.look), [("corpus", "")])

    def look(self) -> Any:
        return BaseService.get_or_none(Corpus, self.corpus.pk, self.reader)

    def test_an_answer_that_is_rolled_back_was_opened_all_the_same(self):
        def look():
            with transaction.atomic():
                self.look()
                transaction.set_rollback(True)

        self.assertEqual(self.opened(look), [("corpus", "")])

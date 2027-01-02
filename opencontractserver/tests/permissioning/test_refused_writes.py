"""``walls.AuditEvent`` says which writes were refused, and to whom."""

import asyncio
from typing import Any, ClassVar
from unittest.mock import patch

from asgiref.sync import sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from channels.testing import WebsocketCommunicator
from django.contrib.auth.models import AnonymousUser
from django.core.signals import request_finished
from django.db import (
    InterfaceError,
    close_old_connections,
    connection,
    transaction,
)
from django.http import HttpResponse
from django.test import (
    RequestFactory,
    TestCase,
    TransactionTestCase,
    override_settings,
)
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from walls import barriers
from walls.models import AuditEvent

from config.jwt_auth.shortcuts import get_token
from config.middleware import CurrentRequestMiddleware
from config.websocket.auth_handshake import AuthHandshakeMixin
from config.websocket.consumers.unified_agent_conversation import (
    UnifiedAgentConsumer,
)
from opencontractserver.analyzer.models import Analysis, Analyzer, GremlinEngine
from opencontractserver.annotations.models import Annotation, AnnotationLabel, Note
from opencontractserver.annotations.services.annotation_service import AnnotationService
from opencontractserver.annotations.services.label_service import LabelService
from opencontractserver.constants.permissioning import (
    MAX_REFUSALS_AT_ONCE,
    WRITE_REFUSED,
)
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
)
from opencontractserver.conversations.services import ConversationService
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusCategory,
    CorpusFolder,
)
from opencontractserver.corpuses.services.paths import CorpusPathService
from opencontractserver.documents.models import (
    Document,
    DocumentRelationship,
    IngestionSource,
)
from opencontractserver.documents.services.relationships import (
    DocumentRelationshipService,
)
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.extracts.services.extract_service import ExtractService
from opencontractserver.llms.tools.moderation_tools import delete_message
from opencontractserver.shared.refusals import Refusals, stored_afterwards
from opencontractserver.shared.services.authorization import refused
from opencontractserver.shared.services.authorization.roles import own_row
from opencontractserver.shared.services.base import BaseService
from opencontractserver.tasks.permissioning_tasks import make_corpus_public_task
from opencontractserver.tests.helpers import execute_as
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User, UserExport
from opencontractserver.users.services import automation_credentials
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user
from opencontractserver.worker_uploads.models import CorpusAccessToken, WorkerAccount
from opencontractserver.worker_uploads.services import CorpusAccessTokenService

LOGGER = "opencontractserver.shared.refusals"
ACCESS_LOG = "opencontractserver.shared.services.authorization"


class RefusalCase(TestCase):
    owner: ClassVar[User]
    reader: ClassVar[User]
    corpus: ClassVar[Corpus]

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user("refusal-owner")
        cls.reader = User.objects.create_user("refusal-reader")
        cls.corpus = Corpus.objects.create(title="Deals", creator=cls.owner)
        set_permissions_for_obj_to_user(cls.reader, cls.corpus, [P.READ])

    def attempt(self, query, by=None, **variables) -> Any:
        """Whether the mutation succeeded. The rest is as in a request."""
        refusals = Refusals()
        with refusals.collecting():
            try:
                data = execute_as(by or self.reader, query, **variables)
            except AssertionError:  # Some of them raise their refusals.
                succeeded = False
            else:
                succeeded = all(result["ok"] for result in data.values())
        refusals.store()
        return succeeded

    def refused(self, query, **options) -> list[tuple[Any, ...]]:
        """What the refused mutation leaves in the audit trail."""
        AuditEvent.objects.filter(action=WRITE_REFUSED).delete()
        self.assertFalse(self.attempt(query, **options))
        return [row[1:] for row in self.refusals()]

    def refusals(self) -> list[tuple[Any, ...]]:
        """(who, permission, model, object) of each entry, oldest first."""
        rows = AuditEvent.objects.filter(action=WRITE_REFUSED).order_by("pk")
        return [
            (
                row.actor_repr,
                row.permission,
                row.content_type and row.content_type.model,
                row.object_pk,
            )
            for row in rows
        ]


class WhatIsRecordedTests(RefusalCase):
    def test_a_refused_change_names_the_person_the_right_and_the_object(self):
        denied = BaseService.require_permission(self.corpus, self.reader, P.UPDATE)
        self.assertTrue(denied)
        self.assertEqual(
            self.refusals(),
            [("refusal-reader", "update_corpus", "corpus", str(self.corpus.pk))],
        )
        (event,) = AuditEvent.objects.filter(action=WRITE_REFUSED)
        self.assertEqual(event.actor, self.reader)

    def test_reads_questions_and_what_is_allowed_leave_nothing(self):
        private = Corpus.objects.create(title="Private", creator=self.owner)
        self.assertTrue(BaseService.require_permission(private, self.reader, P.READ))
        self.assertFalse(BaseService.user_has(self.corpus, self.reader, P.UPDATE))
        self.assertIsNone(BaseService.get_or_none(Corpus, private.pk, self.reader))
        with self.assertLogs(ACCESS_LOG, "INFO"):
            pks = [private.pk]
            self.assertIsNone(
                BaseService.get_all_or_none(Corpus, pks, self.reader, P.READ)
            )
        self.assertEqual(
            BaseService.require_permission(self.corpus, self.owner, P.UPDATE), ""
        )
        self.assertEqual(self.refusals(), [])

    def test_a_lookup_for_a_write_and_a_batch(self):
        documents = [
            Document.objects.create(title="D", creator=self.owner) for _ in range(2)
        ]
        pks = [document.pk for document in documents]
        self.assertIsNone(
            BaseService.get_or_none(Document, pks[0], self.reader, P.DELETE)
        )
        self.assertIsNone(
            BaseService.get_all_or_none(Document, pks, self.reader, P.UPDATE)
        )
        self.assertIsNone(BaseService.get_or_none(Document, 0, self.reader, P.DELETE))
        self.assertCountEqual(
            [row[1:] for row in self.refusals()],
            [
                ("remove_document", "document", str(pks[0])),
                ("update_document", "document", str(pks[0])),
                ("update_document", "document", str(pks[1])),
            ],
        )

    def test_a_visitor_leaves_only_the_line_in_the_log(self):
        with self.assertLogs(ACCESS_LOG, "INFO") as logs:
            BaseService.require_permission(self.corpus, AnonymousUser(), P.CRUD)
        self.assertIn("Access denied: user=None", logs.output[0])
        self.assertEqual(self.refusals(), [])

    def test_which_permission_a_bundle_or_an_alias_stands_for(self):
        for action in (P.EDIT, P.UPDATE, P.CRUD):
            BaseService.require_permission(self.corpus, self.reader, action)
        self.assertEqual(
            [row[1] for row in self.refusals()],
            ["update_corpus", "update_corpus", "crud_corpus"],
        )

    def test_a_person_that_is_named_by_id(self):
        refused(self.reader.pk, self.corpus, P.UPDATE)
        (event,) = AuditEvent.objects.filter(action=WRITE_REFUSED)
        self.assertEqual(event.actor, self.reader)

    def test_an_upload_next_to_a_file_of_the_same_name_is_not_refused(self):
        set_permissions_for_obj_to_user(self.reader, self.corpus, [P.READ, P.UPDATE])
        source = Document.objects.create(title="report.txt", creator=self.owner)
        self.corpus.add_document(
            document=source, user=self.owner, path="/documents/report.txt"
        )
        path = CorpusPathService.resolve_named_update_path(
            self.corpus, "report.txt", self.reader, "report.txt"
        )
        self.assertNotEqual(path, "/documents/report.txt")
        self.assertEqual(self.refusals(), [])

    def test_it_can_be_switched_off(self):
        with override_settings(AUDIT_REFUSED_WRITES=False):
            BaseService.require_permission(self.corpus, self.reader, P.UPDATE)
        self.assertEqual(self.refusals(), [])


class WhenItIsStoredTests(RefusalCase):
    def refuse(self):
        self.assertTrue(
            BaseService.require_permission(self.corpus, self.reader, P.UPDATE)
        )

    def answer(self, view):
        return CurrentRequestMiddleware(view)(RequestFactory().post("/"))

    def send(self, response):
        """What a server does last, without closing the connection of the test."""
        request_finished.disconnect(close_old_connections)
        try:
            response.close()
        finally:
            request_finished.connect(close_old_connections)

    def test_nothing_is_stored_before_the_answer_is_out(self):
        """Whoever measures the time must not learn which rows of others exist."""
        source = IngestionSource.objects.create(name="Inbox", creator=self.owner)
        rows = IngestionSource.objects.all()
        costs = []

        def view(request):
            for pk in (source.pk, source.pk + 1000):
                with CaptureQueriesContext(connection) as queries:
                    self.assertIsNone(own_row(rows, pk, self.reader, P.DELETE))
                costs.append(len(queries))
            return HttpResponse("done")

        response = self.answer(view)
        self.assertEqual(costs, [1, 1])
        self.assertEqual(self.refusals(), [])
        self.send(response)
        # The one that exists, and not the other.
        self.assertEqual(
            self.refusals(),
            [
                (
                    "refusal-reader",
                    "remove_ingestionsource",
                    "ingestionsource",
                    str(source.pk),
                )
            ],
        )

    def test_what_a_request_repeats_is_stored_once_and_not_without_end(self):
        def view(request):
            for _ in range(3):
                self.refuse()
            for row in rows:
                BaseService.require_permission(row, self.reader, P.DELETE)
            return HttpResponse("done")

        rows = CorpusCategory.objects.bulk_create(
            CorpusCategory(name=f"C{number}", creator=self.owner)
            for number in range(MAX_REFUSALS_AT_ONCE)
        )
        response = self.answer(view)
        with self.assertLogs(LOGGER, "WARNING") as logs:
            self.send(response)
        self.assertIn("1 more", logs.output[0])
        stored = self.refusals()
        self.assertEqual(len(stored), MAX_REFUSALS_AT_ONCE)
        self.assertEqual([row[1] for row in stored].count("update_corpus"), 1)

    def test_made_up_ids_do_not_crowd_out_a_refusal(self):
        def view(request):
            for number in range(1, 2 * MAX_REFUSALS_AT_ONCE):
                refused(self.reader, Corpus, P.DELETE, pk=self.corpus.pk + number)
            refused(self.reader, Corpus, P.DELETE, pk=self.corpus.pk)
            return HttpResponse("done")

        self.send(self.answer(view))
        self.assertEqual(
            [row[1:] for row in self.refusals()],
            [("remove_corpus", "corpus", str(self.corpus.pk))],
        )

    def test_nobody_can_spoil_the_record_with_an_id(self):
        def view(request):
            for pk in ("0" * 300 + str(self.corpus.pk), "9" * 400, "x", ""):
                refused(self.reader, Corpus, P.DELETE, pk=pk)
            refused(self.reader, Analyzer, P.DELETE, pk="a\nforged line")
            self.refuse()
            return HttpResponse("done")

        with self.assertLogs(ACCESS_LOG, "INFO") as logs:
            self.send(self.answer(view))
        self.assertNotIn("forged", "".join(logs.output))
        self.assertCountEqual(
            [row[1:] for row in self.refusals()],
            [
                ("remove_corpus", "corpus", str(self.corpus.pk)),
                ("update_corpus", "corpus", str(self.corpus.pk)),
            ],
        )

    def test_a_task_that_is_rolled_back_leaves_them_too(self):
        make_corpus_public_task.apply(
            kwargs={"corpus_id": self.corpus.pk, "publisher_id": self.reader.pk}
        )
        self.assertEqual(
            [row[1:] for row in self.refusals()],
            [("permission_corpus", "corpus", str(self.corpus.pk))],
        )

    def test_what_comes_later_is_stored_at_once(self):
        """Work that a request or message left behind outlives what collects for it."""
        refusals = Refusals()
        with refusals.collecting():
            refusals.store()
            self.refuse()
        self.assertEqual(len(self.refusals()), 1)

    def test_a_request_that_is_rolled_back_leaves_its_refusals(self):
        def view(request):
            with transaction.atomic():
                self.refuse()
                self.assertEqual(self.refusals(), [])
                raise PermissionError("The whole request is undone.")

        with self.assertRaises(PermissionError):
            CurrentRequestMiddleware(view)(RequestFactory().post("/"))
        self.assertEqual(len(self.refusals()), 1)

    def test_a_real_request(self):
        """Through the middleware and the transaction of the request."""
        query = """mutation ($id: String!, $title: String) {
            updateCorpus(id: $id, title: $title) { ok }
        }"""
        corpus_id = to_global_id("CorpusType", self.corpus.pk)
        response = self.client.post(
            "/graphql/",
            {"query": query, "variables": {"id": corpus_id, "title": "Mine"}},
            content_type="application/json",
            headers={"Authorization": f"Bearer {get_token(self.reader)}"},
        )
        self.assertFalse((response.json()["data"]["updateCorpus"] or {}).get("ok"))
        self.assertEqual(
            self.refusals(),
            [("refusal-reader", "update_corpus", "corpus", str(self.corpus.pk))],
        )

    def test_a_write_to_what_is_behind_a_wall(self):
        """The person has the right, and does not even find the corpus."""
        set_permissions_for_obj_to_user(self.reader, self.corpus, [P.CRUD])
        barriers.screen("Conflict", parties=[self.reader], objects=[self.corpus])
        corpus = to_global_id("CorpusType", self.corpus.pk)
        write = """mutation ($id: String!) {
            updateCorpus(id: $id, title: "Mine") { ok }
        }"""
        read = "query ($id: ID!) { corpus(id: $id) { title } }"
        with override_settings(WALLS_ENFORCE_WALLS=True):
            for query, expected in (
                (read, []),
                (write, [("read_corpus", "corpus", str(self.corpus.pk))]),
            ):
                self.client.post(
                    "/graphql/",
                    {"query": query, "variables": {"id": corpus}},
                    content_type="application/json",
                    headers={"Authorization": f"Bearer {get_token(self.reader)}"},
                )
                self.assertEqual([row[1:] for row in self.refusals()], expected)

    def test_the_answer_does_not_depend_on_the_record(self):
        with (
            patch.object(AuditEvent.objects, "bulk_create", side_effect=InterfaceError),
            self.assertLogs(LOGGER, "ERROR"),
        ):
            self.refuse()
        self.assertTrue(Corpus.objects.exists())

    def test_an_event_loop_leaves_the_line_in_the_log(self):
        async def refuse():
            refused(self.reader, self.corpus, P.UPDATE)

        with self.assertLogs(ACCESS_LOG, "INFO") as logs:
            asyncio.run(refuse())
        self.assertIn("Access denied", logs.output[0])
        self.assertEqual(self.refusals(), [])


class RolesTests(RefusalCase):
    """What stays with administrators and authors asks no ``user_can``."""

    def test_what_is_for_administrators(self):
        category = CorpusCategory.objects.create(name="M&A", creator=self.owner)
        engine = GremlinEngine.objects.create(url="http://gremlin", creator=self.owner)
        analysis = Analysis.objects.create(
            analyzer=Analyzer.objects.create(host_gremlin=engine, creator=self.owner),
            creator=self.owner,
        )
        for query, variables, permission, object_pk in (
            (
                'mutation { createCorpusCategory(name: "Tax") { ok } }',
                {},
                "create_corpuscategory",
                "",
            ),
            (
                "mutation ($id: ID!) { deleteCorpusCategory(id: $id) { ok } }",
                {"id": to_global_id("CorpusCategoryType", category.pk)},
                "remove_corpuscategory",
                str(category.pk),
            ),
            (
                'mutation { createWorkerAccount(name: "bot") { ok } }',
                {},
                "create_workeraccount",
                "",
            ),
            (
                "mutation { resetPipelineSettings { ok } }",
                {},
                "update_pipelinesettings",
                "",
            ),
            (
                "mutation ($id: String!) { makeAnalysisPublic(analysisId: $id) { ok } }",
                {"id": to_global_id("AnalysisType", analysis.pk)},
                "permission_analysis",
                str(analysis.pk),
            ),
        ):
            with self.subTest(permission):
                AuditEvent.objects.filter(action=WRITE_REFUSED).delete()
                self.assertFalse(self.attempt(query, **variables))
                (row,) = self.refusals()
                self.assertEqual((row[1], row[3]), (permission, object_pk))

    def test_an_administrators_action_on_nothing_is_refused_as_well(self):
        query = "mutation ($id: ID!) { deleteCorpusCategory(id: $id) { ok } }"
        for pk in ("999999", "zz"):
            self.assertEqual(
                self.refused(query, id=to_global_id("CorpusCategoryType", pk)),
                [("remove_corpuscategory", "corpuscategory", "")],
            )

    def test_what_stays_with_the_author(self):
        by_owner = {"creator": self.owner}
        note = Note.objects.create(
            title="N",
            document=self.corpus.add_document(
                document=Document.objects.create(title="D", **by_owner),
                user=self.owner,
            )[0],
            corpus=self.corpus,
            **by_owner,
        )
        set_permissions_for_obj_to_user(self.reader, note.document, [P.READ, P.UPDATE])
        set_permissions_for_obj_to_user(self.reader, self.corpus, [P.READ, P.UPDATE])
        schema = Fieldset.objects.create(name="S", **by_owner)
        set_permissions_for_obj_to_user(self.reader, schema, [P.CRUD])
        column = Column.objects.create(
            name="C", fieldset=schema, output_type="str", **by_owner
        )
        label = AnnotationLabel.objects.create(
            text="L", label_type="SPAN_LABEL", is_public=True, **by_owner
        )
        source = IngestionSource.objects.create(name="Inbox", **by_owner)
        moderator = {
            "corpus": to_global_id("CorpusType", self.corpus.pk),
            "user": to_global_id("UserType", self.reader.pk),
        }
        for query, variables, row, permission in (
            (
                """mutation ($id: ID!) {
                    updateNote(noteId: $id, newContent: "x") { ok }
                }""",
                {"id": to_global_id("NoteType", note.pk)},
                note,
                "update_note",
            ),
            (
                "mutation ($id: ID!) { deleteColumn(id: $id) { ok } }",
                {"id": to_global_id("ColumnType", column.pk)},
                column,
                "remove_column",
            ),
            (
                "mutation ($ids: [String]!) { deleteMultipleAnnotationLabels("
                "annotationLabelIdsToDelete: $ids) { ok } }",
                {"ids": [to_global_id("AnnotationLabelType", label.pk)]},
                label,
                "remove_annotationlabel",
            ),
            (
                "mutation ($id: ID!) { deleteIngestionSource(id: $id) { ok } }",
                {"id": to_global_id("IngestionSourceType", source.pk)},
                source,
                "remove_ingestionsource",
            ),
            (
                """mutation ($corpus: String!, $user: String!) {
                    addModerator(
                        corpusId: $corpus, userId: $user, permissions: []
                    ) { ok }
                }""",
                moderator,
                self.corpus,
                "permission_corpus",
            ),
        ):
            with self.subTest(permission):
                AuditEvent.objects.filter(action=WRITE_REFUSED).delete()
                self.assertFalse(self.attempt(query, **variables))
                self.assertIn(
                    ("refusal-reader", permission, row._meta.model_name, str(row.pk)),
                    self.refusals(),
                )

    def test_tokens_and_moderation(self):
        account = WorkerAccount.create_with_user(name="bot", creator=self.owner)
        result = CorpusAccessTokenService.create_token(
            self.reader, worker_account_id=account.pk, corpus_id=self.corpus.pk
        )
        self.assertFalse(result.ok)
        thread = Conversation.objects.create(
            title="T",
            conversation_type=ConversationTypeChoices.THREAD,
            chat_with_corpus=self.corpus,
            creator=self.owner,
        )
        lock = "mutation ($id: String!) { lockThread(conversationId: $id) { ok } }"
        self.assertFalse(
            self.attempt(lock, id=to_global_id("ConversationType", thread.pk))
        )
        self.assertEqual(
            [row[1:] for row in self.refusals()],
            [
                ("permission_corpus", "corpus", str(self.corpus.pk)),
                ("update_conversation", "conversation", str(thread.pk)),
            ],
        )

    def test_deleting_is_recorded_as_deleting(self):
        thread = Conversation.objects.create(
            title="T",
            conversation_type=ConversationTypeChoices.THREAD,
            chat_with_corpus=self.corpus,
            creator=self.owner,
        )
        message = ChatMessage.objects.create(
            conversation=thread, msg_type="HUMAN", content="Hi", creator=self.owner
        )
        refusals = Refusals()
        with refusals.collecting():
            for action in ("soft_delete_thread", "pin"):
                result = ConversationService.moderate(self.reader, thread.pk, action)
                self.assertFalse(result.ok)
            with self.assertRaises(PermissionError):
                delete_message(message.pk, "", self.reader.pk)
        refusals.store()
        self.assertEqual(
            [row[1:] for row in self.refusals()],
            [
                ("remove_conversation", "conversation", str(thread.pk)),
                ("update_conversation", "conversation", str(thread.pk)),
                ("remove_chatmessage", "chatmessage", str(message.pk)),
            ],
        )

    def test_a_token_of_somebody_else_costs_the_same_as_none(self):
        account = WorkerAccount.create_with_user(name="bot", creator=self.owner)
        created = CorpusAccessTokenService.create_token(
            self.owner, worker_account_id=account.pk, corpus_id=self.corpus.pk
        )
        self.assertTrue(created.ok, created.error)
        token = CorpusAccessToken.objects.get()
        costs = []
        for pk in (token.pk, token.pk + 1):
            refusals = Refusals()
            with refusals.collecting(), CaptureQueriesContext(connection) as queries:
                result = CorpusAccessTokenService.revoke_token(self.reader, pk)
            self.assertFalse(result.ok)
            costs.append(len(queries))
            refusals.store()
        self.assertEqual(costs, [1, 1])
        self.assertEqual(
            [row[1:] for row in self.refusals()],
            [("update_corpusaccesstoken", "corpusaccesstoken", str(token.pk))],
        )

    def test_own_row_tells_nothing_about_a_missing_row(self):
        rows = Corpus.objects.all()
        for pk in (0, "nonsense", None):
            self.assertIsNone(own_row(rows, pk, self.reader, P.DELETE))
        self.assertEqual(self.refusals(), [])
        self.assertEqual(
            own_row(rows, self.corpus.pk, self.owner, P.DELETE), self.corpus
        )
        with override_settings(WALLS_ENFORCE_WALLS=True):
            barriers.screen("S", parties=[self.owner], objects=[self.corpus])
            self.assertIsNone(own_row(rows, self.corpus.pk, self.owner, P.DELETE))
        self.assertEqual(len(self.refusals()), 1)


class SocketTests(TransactionTestCase):
    def test_a_socket_leaves_them_after_the_message(self):
        owner = User.objects.create_user(username="socket-owner")
        reader = User.objects.create_user(username="socket-reader")
        corpus = Corpus.objects.create(title="Deals", creator=owner)

        class Editor(AuthHandshakeMixin, AsyncWebsocketConsumer):
            async def connect(self):
                await self.accept_with_auth()

            async def _validate_resource_permissions(self, user):
                return True

            async def receive(self, text_data=None, bytes_data=None):
                await sync_to_async(try_in_vain)()
                await self.send(text_data="refused")

        @transaction.atomic
        def try_in_vain():
            BaseService.require_permission(corpus, reader, P.UPDATE)
            transaction.set_rollback(True)

        async def talk():
            socket = WebsocketCommunicator(Editor.as_asgi(), "/")
            socket.scope["user"] = reader
            await socket.connect()
            await socket.receive_from()  # AUTH_OK
            await socket.send_to("edit")
            await socket.receive_from()
            await socket.disconnect()

        asyncio.run(talk())
        self.assertTrue(
            AuditEvent.objects.filter(action=WRITE_REFUSED, actor=reader).exists()
        )

    def test_an_agent_turn_outlives_the_message(self):
        """The socket answers the next message while the agent still works."""
        reader = User.objects.create_user(username="chat-reader")
        corpus = Corpus.objects.create(
            title="Deals", creator=User.objects.create_user(username="chat-owner")
        )
        consumer = UnifiedAgentConsumer()
        consumer._is_connected = True
        consumer.user_id = consumer.conversation_id = None

        async def turn():
            await asyncio.sleep(0.01)
            await sync_to_async(refused)(reader, corpus, P.UPDATE)

        async def talk():
            async with stored_afterwards():
                await consumer._submit_turn(turn, background=True)
            await asyncio.gather(*consumer._frame_tasks)

        asyncio.run(talk())
        rows = AuditEvent.objects.filter(action=WRITE_REFUSED, actor=reader)
        self.assertEqual(rows.count(), 1)


class FiltersTests(RefusalCase):
    """Writes that look for the row among those that the person may change."""

    document: ClassVar[Document]
    extract: ClassVar[Extract]
    column: ClassVar[Column]

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        by_owner = {"creator": cls.owner}
        cls.document, _, _ = cls.corpus.add_document(
            document=Document.objects.create(title="D", **by_owner), user=cls.owner
        )
        schema = Fieldset.objects.create(name="S", is_public=True, **by_owner)
        cls.column = Column.objects.create(
            name="C", fieldset=schema, output_type="str", **by_owner
        )
        cls.extract = Extract.objects.create(
            name="E", corpus=cls.corpus, fieldset=schema, **by_owner
        )
        for row in (cls.document, cls.extract, schema):
            set_permissions_for_obj_to_user(cls.reader, row, [P.READ])

    def test_each_of_them_leaves_a_record(self):
        by_owner = {"creator": self.owner}
        cell = Datacell.objects.create(
            extract=self.extract,
            column=self.column,
            document=self.document,
            data={},
            data_definition="str",
            **by_owner,
        )
        loose = Document.objects.create(title="Loose", **by_owner)
        export = UserExport.objects.create(name="X", **by_owner)
        for query, variables, permission, row in (
            (
                """mutation ($corpus: String!, $document: String!) {
                    addAnnotation(
                        corpusId: $corpus, documentId: $document, page: 0, json: {},
                        rawText: "x", annotationType: TOKEN_LABEL,
                        annotationLabelId: "x"
                    ) { ok }
                }""",
                {
                    "corpus": to_global_id("CorpusType", self.corpus.pk),
                    "document": to_global_id("DocumentType", self.document.pk),
                },
                "create_document",
                self.document,
            ),
            (
                """mutation ($id: ID!, $document: ID!) {
                    addDocsToExtract(extractId: $id, documentIds: [$document]) { ok }
                }""",
                {
                    "id": to_global_id("ExtractType", self.extract.pk),
                    "document": to_global_id("DocumentType", self.document.pk),
                },
                "update_extract",
                self.extract,
            ),
            (
                "mutation ($id: ID!) { startExtract(extractId: $id) { ok } }",
                {"id": to_global_id("ExtractType", self.extract.pk)},
                "update_extract",
                self.extract,
            ),
            (
                "mutation ($id: String!) { approveDatacell(datacellId: $id) { ok } }",
                {"id": to_global_id("DatacellType", cell.pk)},
                "update_datacell",
                cell,
            ),
            (
                'mutation ($id: ID!) { updateFieldset(id: $id, name: "x") { ok } }',
                {"id": to_global_id("FieldsetType", self.column.fieldset_id)},
                "update_fieldset",
                self.column.fieldset,
            ),
            (
                """mutation ($id: ID!) {
                    createColumn(
                        fieldsetId: $id, name: "x", outputType: "str", query: "x"
                    ) { ok }
                }""",
                {"id": to_global_id("FieldsetType", self.column.fieldset_id)},
                "update_fieldset",
                self.column.fieldset,
            ),
            (
                'mutation ($id: ID!) { updateColumn(id: $id, name: "x") { ok } }',
                {"id": to_global_id("ColumnType", self.column.pk)},
                "update_column",
                self.column,
            ),
            (
                "mutation ($id: String!) { deleteExport(id: $id) { ok } }",
                {"id": to_global_id("UserExportType", export.pk)},
                "read_userexport",
                export,
            ),
            (
                """mutation ($id: String!) {
                    deleteMultipleDocuments(documentIdsToDelete: [$id]) { ok }
                }""",
                {"id": to_global_id("DocumentType", loose.pk)},
                "remove_document",
                loose,
            ),
            (
                """mutation ($id: ID!) {
                    updateCorpusMemory(
                        corpusId: $id, personal: false, content: "x", baseVersion: ""
                    ) { ok }
                }""",
                {"id": to_global_id("CorpusType", self.corpus.pk)},
                "crud_corpus",
                self.corpus,
            ),
        ):
            with self.subTest(query.split("{")[1].split("(")[0].strip()):
                recorded = self.refused(query, **variables)
                entry = (permission, row._meta.model_name, str(row.pk))
                self.assertEqual(recorded, [entry])

    def test_what_the_person_cannot_even_read(self):
        """Behind most of these there is a plain "not found"."""
        private = Corpus.objects.create(title="Private", creator=self.owner)
        folder = CorpusFolder.objects.create(
            name="F", corpus=private, creator=self.owner
        )
        document, _, _ = private.add_document(
            document=Document.objects.create(title="P", creator=self.owner),
            user=self.owner,
        )
        annotation = Annotation.objects.create(
            document=document, corpus=private, creator=self.owner
        )
        extract = Extract.objects.create(
            name="P", corpus=private, fieldset=self.extract.fieldset, creator=self.owner
        )
        for query, row, type_name, verb in (
            (
                """mutation ($id: ID!) {
                    updateCorpusFolder(folderId: $id, name: "x") { ok }
                }""",
                folder,
                "CorpusFolderType",
                "update",
            ),
            (
                'mutation ($id: ID!) { updateExtract(id: $id, title: "x") { ok } }',
                extract,
                "ExtractType",
                "update",
            ),
            (
                "mutation ($id: ID!) { approveAnnotation(annotationId: $id) { ok } }",
                annotation,
                "AnnotationType",
                "comment",
            ),
            (
                'mutation ($id: String!) { updateCorpus(id: $id, title: "x") { ok } }',
                private,
                "CorpusType",
                "read",
            ),
        ):
            with self.subTest(type_name):
                model = row._meta.model_name
                self.assertEqual(
                    self.refused(query, id=to_global_id(type_name, row.pk)),
                    [(f"{verb}_{model}", model, str(row.pk))],
                )

    def test_a_second_attempt_does_not_hide_the_first(self):
        """The same document, in the corpus that it is in and in one of their own."""
        own = Corpus.objects.create(title="Own", creator=self.reader)
        refusals = Refusals()
        with refusals.collecting():
            for corpus in (self.corpus, own):
                parents = AnnotationService.creation_parents(
                    self.reader, corpus.pk, self.document.pk
                )
                self.assertIsNone(parents)
        refusals.store()
        self.assertEqual(
            [row[1:] for row in self.refusals()],
            [("create_document", "document", str(self.document.pk))],
        )

    def test_nobody_is_refused_what_is_theirs(self):
        """These fail as well, but not for want of a right."""
        thread = Conversation.objects.create(title="T", creator=self.owner)
        message = ChatMessage.objects.create(
            conversation=thread, msg_type="HUMAN", content="x", creator=self.owner
        )
        delete = "mutation ($id: ID!) { deleteMessage(messageId: $id) { ok } }"
        message_id = to_global_id("MessageType", message.pk)
        self.assertTrue(self.attempt(delete, by=self.owner, id=message_id))
        self.assertEqual(self.refused(delete, by=self.owner, id=message_id), [])

        loose = Document.objects.create(title="Loose", creator=self.owner)
        self.assertIsNone(
            AnnotationService.creation_parents(self.owner, self.corpus.pk, loose.pk)
        )
        self.assertEqual(self.refusals(), [])

        metadata = Fieldset.objects.create(
            name="M", corpus=self.corpus, creator=self.owner
        )
        column = Column.objects.create(
            name="C", fieldset=metadata, output_type="str", creator=self.owner
        )
        update = 'mutation ($id: ID!) { updateColumn(id: $id, name: "x") { ok } }'
        column_id = to_global_id("ColumnType", column.pk)
        self.assertEqual(self.refused(update, by=self.owner, id=column_id), [])

    def test_what_nobody_can_change_is_not_refused(self):
        """Neither its owner could, so the reader is not refused for want of a right."""
        by_owner = {"creator": self.owner}
        label = AnnotationLabel.objects.create(
            text="L", is_public=True, read_only=True, **by_owner
        )
        changed = LabelService.require_change(self.reader, label.pk, P.UPDATE)
        self.assertEqual(changed.error, LabelService.NOT_FOUND)
        self.assertFalse(LabelService.delete_labels(self.reader, [label.pk]).ok)

        Extract.objects.filter(pk=self.extract.pk).update(finished=timezone.now())
        with self.assertRaises(PermissionError):
            ExtractService.editable_for_documents(self.reader, self.extract.pk)

        metadata = Fieldset.objects.create(name="M", corpus=self.corpus, **by_owner)
        column = Column.objects.create(
            name="C", fieldset=metadata, output_type="str", **by_owner
        )
        self.assertFalse(ExtractService.delete_column(self.owner, column.pk).ok)
        value = Datacell.objects.create(
            column=column,
            document=self.document,
            data={"value": "x"},
            data_definition="str",
            **by_owner,
        )
        with self.assertRaises(Datacell.DoesNotExist):
            ExtractService.editable_datacell(self.owner, value.pk)

        other, _, _ = self.corpus.add_document(
            document=Document.objects.create(title="Other", **by_owner),
            user=self.owner,
        )
        link = DocumentRelationship.objects.create(
            source_document=self.document,
            target_document=other,
            corpus=self.corpus,
            relationship_type="NOTES",
            **by_owner,
        )
        self.corpus.remove_document(document=other, user=self.owner)
        self.assertIsNone(
            DocumentRelationshipService.get_relationship_by_id(
                self.owner, link.pk, action=P.DELETE
            )
        )
        self.assertEqual(self.refusals(), [])

    def test_a_later_version_that_keeps_an_earlier_one(self):
        """The hold is on the last version, and the first was asked for."""
        first = Document.objects.create(title="v1", creator=self.owner)
        last = Document.objects.create(title="v2", creator=self.owner, parent=first)
        barriers.hold("Hold", objects=[last], permissions=["documents.remove_document"])
        query = """mutation ($id: String!) {
            deleteMultipleDocuments(documentIdsToDelete: [$id]) { ok }
        }"""
        with override_settings(WALLS_ENFORCE_WALLS=True):
            recorded = self.refused(
                query, by=self.owner, id=to_global_id("DocumentType", first.pk)
            )
        self.assertEqual(recorded, [("remove_document", "document", str(last.pk))])

    def test_what_is_not_there_was_not_refused(self):
        query = 'mutation ($id: ID!) { updateColumn(id: $id, name: "x") { ok } }'
        for pk in (0, "x"):
            self.assertEqual(self.refused(query, id=to_global_id("ColumnType", pk)), [])

    def test_a_filed_document_stays_whoever_asks(self):
        """That is no question of rights, so it is no refusal."""
        query = """mutation ($id: String!) {
            deleteMultipleDocuments(documentIdsToDelete: [$id]) { ok }
        }"""
        document = to_global_id("DocumentType", self.document.pk)
        execute_as(self.owner, query, id=document)
        self.assertTrue(Document.objects.filter(pk=self.document.pk).exists())
        self.assertEqual(self.refusals(), [])

    def test_a_credential_of_somebody_else_and_one_without_the_scope(self):
        credential, token = automation_credentials.mint(
            user=self.owner, name="CI", scopes=["corpus:read"], corpus_ids=None
        )
        query = """mutation ($id: UUID!) {
            revokeAutomationCredential(id: $id) { id }
        }"""
        self.assertEqual(
            self.refused(query, id=str(credential.pk)),
            [
                (
                    "update_automationcredential",
                    "automationcredential",
                    str(credential.pk),
                )
            ],
        )
        AuditEvent.objects.filter(action=WRITE_REFUSED).delete()
        user = automation_credentials.authenticate_token(token).user
        corpus = to_global_id("CorpusType", self.corpus.pk)
        for query, recorded in (
            ("query ($id: ID!) { corpus(id: $id) { documentCount } }", 0),
            (
                """mutation ($id: String!) {
                    updateCorpus(id: $id, title: "Mine") { ok }
                }""",
                1,
            ),
        ):
            with self.assertRaises(AssertionError):
                execute_as(user, query, id=corpus)
            self.assertEqual(len(self.refusals()), recorded)
        self.assertEqual(self.refusals()[0][1], "use_automationcredential")


class AuditAdminTests(RefusalCase):
    def test_the_admin_site_lists_and_filters_them(self):
        BaseService.require_permission(self.corpus, self.reader, P.UPDATE)
        self.client.force_login(
            User.objects.create_superuser(username="auditor", password="x")
        )
        url = reverse("admin:walls_auditevent_changelist")
        page = self.client.get(url, {"action": WRITE_REFUSED})
        self.assertContains(page, "refusal-reader")
        self.assertContains(page, "Write refused")
        self.assertEqual(page.context["cl"].result_count, 1)
        everything = self.client.get(url).context["cl"].result_count
        self.assertEqual(everything, AuditEvent.objects.count())

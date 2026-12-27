"""``walls.AuditEvent`` says who gave whom which rights, whatever the way in."""

import asyncio
import json
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from asgiref.sync import sync_to_async
from celery.app.trace import trace_task
from channels.generic.websocket import AsyncWebsocketConsumer
from django.conf import settings
from django.contrib.auth.models import AnonymousUser, Group
from django.core.asgi import get_asgi_application
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from walls import audit
from walls.models import AuditEvent
from walls.shortcuts import assign_perm

from config.celery_app import app as celery_app
from config.graphql_auth0_auth.utils import get_auth0_user_from_token
from config.jwt_auth.shortcuts import get_token
from config.websocket.auth_handshake import AuthHandshakeMixin
from opencontractserver.agents.services import AgentConfigurationService
from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.analyzer.services import AnalysisLifecycleService
from opencontractserver.conversations.models import Conversation
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import (
    DocumentLifecycleService,
    FolderCRUDService,
)
from opencontractserver.document_imports.services import _resolve_corpus_for_edit
from opencontractserver.documents.document_service import DocumentService
from opencontractserver.documents.models import Document
from opencontractserver.documents.services import DocumentVersionService
from opencontractserver.documents.versioning import import_document
from opencontractserver.shared.audit_actor import acting_as, acting_for
from opencontractserver.shared.services.authorization.corpuses import (
    active_paths,
    can_replace_document,
)
from opencontractserver.shared.services.base import BaseService
from opencontractserver.tests.test_worker_authority_sections import (
    _make_payload as section_payload,
)
from opencontractserver.tests.test_worker_uploads import _make_fake_pdf, _make_metadata
from opencontractserver.tests.websocket_communicator import WebsocketCommunicator
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import (
    copy_grants,
    set_permissions_for_obj_to_user,
)
from opencontractserver.worker_uploads.models import (
    CorpusAccessToken,
    WorkerAccount,
    WorkerAuthoritySectionBatch,
    WorkerDocumentUpload,
)
from opencontractserver.worker_uploads.tasks import (
    process_pending_section_batches,
    process_pending_uploads,
)


def events(obj, **filters):
    """(action, holder, right) of the entries on ``obj``, oldest first."""
    name = obj._meta.model_name
    rows = AuditEvent.objects.filter(
        object_pk=str(obj.pk), content_type__model=name, **filters
    )
    return [
        (row.action, row.principal_repr, row.permission.removesuffix(f"_{name}"))
        for row in rows.order_by("pk")
    ]


def actors(obj):
    rows = AuditEvent.objects.filter(
        object_pk=str(obj.pk), content_type__model=obj._meta.model_name
    )
    return {row.actor_repr for row in rows}


@celery_app.task(name="tests.share_corpus")
def share_corpus(corpus_id, user_id, then=None):
    async def pass_on():
        share_corpus.delay(corpus_id, then)

    if then:
        asyncio.run(pass_on())  # As agents do: on an event loop, where queries fail.
    corpus = Corpus.objects.get(pk=corpus_id)
    set_permissions_for_obj_to_user(user_id, corpus, [P.READ])


class SharingConsumer(AuthHandshakeMixin, AsyncWebsocketConsumer):
    async def connect(self):
        await self.accept_with_auth()

    async def _validate_resource_permissions(self, user):
        return True

    async def receive(self, text_data=None, bytes_data=None):
        corpus_id, user_id = json.loads(text_data)
        await sync_to_async(share_corpus)(corpus_id, user_id)
        await self.send(text_data="shared")


class GrantAuditCase(TestCase):
    def setUp(self):
        self.owner, self.colleague, self.partner = (
            User.objects.create_user(username=name)
            for name in ("owner", "colleague", "partner")
        )
        self.corpus = Corpus.objects.create(title="Deals", creator=self.owner)


class WhatIsRecordedTests(GrantAuditCase):
    """Grants are recorded unless ``WALLS_AUDIT_GRANTS=False``."""

    def share(self, *permissions):
        set_permissions_for_obj_to_user(self.colleague, self.corpus, list(permissions))

    def test_only_the_difference_is_written(self):
        self.share(P.READ, P.UPDATE)
        self.assertCountEqual(
            events(self.corpus),
            [("grant", "colleague", "read"), ("grant", "colleague", "update")],
        )
        AuditEvent.objects.all().delete()

        self.share(P.READ, P.UPDATE)
        self.assertEqual(events(self.corpus), [])

        self.share(P.READ, P.COMMENT)
        self.assertEqual(
            events(self.corpus),
            [("revoke", "colleague", "update"), ("grant", "colleague", "comment")],
        )
        self.share()
        self.assertCountEqual(
            events(self.corpus)[2:],
            [("revoke", "colleague", "read"), ("revoke", "colleague", "comment")],
        )

    def test_replacing_costs_a_fixed_number_of_queries(self):
        self.share(P.READ)
        for permissions, written in (
            ([P.READ], 0),
            ([P.ALL], 1),
            ([P.READ], 1),
            ([P.COMMENT, P.READ, P.UPDATE], 1),
        ):
            with CaptureQueriesContext(
                connection,
            ) as captured:
                self.share(*permissions)
            sql = [
                q["sql"]
                for q in captured
                if "SAVEPOINT" not in q["sql"]
                and 'auth_permission" WHERE' not in q["sql"]
            ]
            # The lock and what is held, then a statement and its entry in the log.
            self.assertLessEqual(len(sql), 2 + 2 * written, sql)

    def test_a_new_version_records_the_grants_it_inherits(self):
        lawyers = Group.objects.create(name="lawyers")

        def write(text):
            return import_document(
                corpus=self.corpus,
                path="/documents/Lease.txt",
                content=text,
                user=self.owner,
                file_type="text/plain",
                title="Lease.txt",
            )[0]

        first = write(b"Draft")
        set_permissions_for_obj_to_user(self.colleague, first, [P.READ, P.UPDATE])
        assign_perm("documents.read_document", lawyers, first)
        with audit.actor(self.partner):
            second = write(b"Final")

        self.assertCountEqual(
            [event for event in events(second) if event[1] != "owner"],
            [
                ("grant", "colleague", "read"),
                ("grant", "colleague", "update"),
                ("grant", "lawyers", "read"),
            ],
        )
        self.assertEqual(actors(second), {"partner"})
        self.assertTrue(second.user_can(self.colleague, P.UPDATE))

    def test_inheriting_costs_the_same_for_any_number_of_people(self):
        def cost(holders: int) -> int:
            first = Document.objects.create(title="Lease", creator=self.owner)
            for n in range(holders):
                user = User.objects.create_user(username=f"reader-{first.pk}-{n}")
                set_permissions_for_obj_to_user(user, first, [P.READ, P.COMMENT])
            second = Document.objects.create(title="Lease", creator=self.owner)
            with CaptureQueriesContext(connection) as captured:
                copy_grants(first, second)
            self.assertEqual(len(events(second)), 2 * holders)
            return len(captured)

        self.assertEqual(cost(1), cost(4))

    def test_a_visitor_is_the_anonymous_account_and_a_group_is_refused(self):
        visitor = AnonymousUser()
        set_permissions_for_obj_to_user(visitor, self.corpus, [P.READ])
        set_permissions_for_obj_to_user(visitor, self.corpus, [])
        name = settings.ANONYMOUS_USER_NAME
        self.assertEqual(
            events(self.corpus), [("grant", name, "read"), ("revoke", name, "read")]
        )
        lawyers: Any = Group.objects.create(name="lawyers")
        with self.assertRaisesMessage(TypeError, "is a group"):
            set_permissions_for_obj_to_user(lawyers, self.corpus, [P.READ])

    def test_refused_changes_are_logged(self):
        """By everyone who can see the thing, but may not do that to it."""
        document, _, _ = self.corpus.add_document(
            document=Document.objects.create(title="Lease", creator=self.owner),
            user=self.owner,
        )
        analysis = Analysis.objects.create(
            analyzer=Analyzer.objects.create(
                id="refused", task_name="refused", creator=self.owner
            ),
            analyzed_corpus=self.corpus,
            creator=self.owner,
        )
        for row in (self.corpus, document, analysis):
            set_permissions_for_obj_to_user(self.partner, row, [P.READ])
        corpus = to_global_id("CorpusType", self.corpus.pk)
        for row, action, attempt in (
            (
                self.corpus,
                P.UPDATE,
                lambda: BaseService.require_permission(
                    self.corpus, self.partner, P.UPDATE
                ),
            ),
            (
                self.corpus,
                P.EDIT,
                lambda: _resolve_corpus_for_edit(self.partner, corpus),
            ),
            (
                self.corpus,
                P.UPDATE,
                lambda: FolderCRUDService.create_folder(
                    self.partner, self.corpus, "Drafts"
                ),
            ),
            (
                self.corpus,
                P.CRUD,
                lambda: AgentConfigurationService.create_agent(
                    self.partner,
                    name="Helper",
                    description="",
                    system_instructions="",
                    scope="CORPUS",
                    corpus=self.corpus,
                ),
            ),
            (
                document,
                P.PERMISSION,
                lambda: DocumentService.set_document_permissions(
                    self.partner, document, self.partner, [P.ALL]
                ),
            ),
            (
                document,
                P.UPDATE,
                lambda: self.client.post(
                    f"/api/readiness/documents/{document.pk}/",
                    HTTP_AUTHORIZATION=f"Bearer {get_token(self.partner)}",
                ),
            ),
            (
                analysis,
                P.DELETE,
                lambda: AnalysisLifecycleService.delete_analysis(
                    self.partner, analysis.pk
                ),
            ),
        ):
            with self.subTest(row=row._meta.label, action=action):
                logger = "opencontractserver.shared.services.authorization"
                with self.assertLogs(logger, "INFO") as logs:
                    attempt()
                self.assertIn(
                    f"Access denied: user={self.partner.pk} action={action.value} "
                    f"object={row._meta.label}:{row.pk}",
                    logs.output[0],
                )

    def test_refusals_inside_a_corpus_are_logged_and_questions_are_not(self):
        document, _, _ = self.corpus.add_document(
            document=Document.objects.create(title="Lease", creator=self.owner),
            user=self.owner,
        )
        folder, _ = FolderCRUDService.create_folder(self.owner, self.corpus, "Drafts")
        assert folder is not None
        partner, corpus = self.partner, self.corpus
        set_permissions_for_obj_to_user(partner, corpus, [P.READ, P.UPDATE])
        set_permissions_for_obj_to_user(partner, document, [P.READ])
        logger = "opencontractserver.shared.services.authorization"

        path = active_paths(corpus.pk).get()
        for action, row, attempt in (
            (
                P.DELETE,
                corpus,
                lambda: FolderCRUDService.delete_folder(partner, folder),
            ),
            (
                P.DELETE,
                corpus,
                lambda: DocumentLifecycleService.empty_trash(partner, corpus),
            ),
            (P.UPDATE, document, lambda: can_replace_document(partner, path)),
        ):
            with self.subTest(row=row._meta.label, action=action):
                with self.assertLogs(logger, "INFO") as logs:
                    attempt()
                self.assertIn(
                    f"action={action.value} object={row._meta.label}:{row.pk}",
                    logs.output[0],
                )
        with self.assertNoLogs(logger, "INFO"):
            self.assertFalse(
                DocumentVersionService.can_restore(partner, document, corpus.pk)
            )


class WhoIsNamedTests(GrantAuditCase):
    def bearer(self, user):
        return {"HTTP_AUTHORIZATION": f"Bearer {get_token(user)}"}

    def test_graphql_names_the_user_of_the_token_or_the_session(self):
        def create(title, **headers):
            query = f'mutation {{ createCorpus(title: "{title}") {{ ok message }} }}'
            response = self.client.post(
                "/graphql/",
                {"query": query},
                content_type="application/json",
                **headers,
            )
            self.assertTrue(response.json()["data"]["createCorpus"]["ok"], response)
            return Corpus.objects.get(title=title)

        self.assertEqual(
            actors(create("Token", **self.bearer(self.colleague))), {"colleague"}
        )
        self.client.force_login(self.partner)
        self.assertEqual(actors(create("Session")), {"partner"})

    def test_rest_names_the_user_of_the_token(self):
        with patch("opencontractserver.documents.signals.chain"):
            response = self.client.post(
                "/api/imports/documents/",
                {
                    "file": SimpleUploadedFile("Lease.txt", b"Ten years"),
                    "title": "Lease",
                    "description": "",
                },
                **self.bearer(self.colleague),
            )
        self.assertIn(response.status_code, (200, 201, 202), response.content)
        document = Document.objects.get(title="Lease", creator=self.colleague)
        self.assertEqual(actors(document), {"colleague"})

    def test_a_new_account_is_nobodys_doing(self):
        """A token may arrive together with the session of somebody else."""
        with acting_as(self.partner), override_settings(CELERY_TASK_ALWAYS_EAGER=False):
            newcomer = get_auth0_user_from_token("auth0|newcomer")
        self.assertEqual(actors(Corpus.objects.get(creator=newcomer)), {""})

    def test_a_script_can_name_the_person(self):
        with audit.actor(self.partner):
            set_permissions_for_obj_to_user(self.colleague, self.corpus, [P.READ])
        self.assertEqual(
            events(self.corpus, actor=self.partner), [("grant", "colleague", "read")]
        )

    def test_a_batch_of_sections_names_the_worker(self):
        account = WorkerAccount.create_with_user(name="crawler", creator=self.owner)
        token, _ = CorpusAccessToken.create_token(
            worker_account=account,
            corpus=self.corpus,
            can_push_authority_sections=True,
        )
        batch = WorkerAuthoritySectionBatch.objects.create(
            corpus_access_token=token, corpus=self.corpus, payload=section_payload()
        )
        process_pending_section_batches.apply().get()
        batch.refresh_from_db()
        self.assertEqual(batch.status, "COMPLETED", batch.error_message)
        rows = AuditEvent.objects.filter(content_type__model="document")
        self.assertEqual({row.actor for row in rows}, {account.user})


@override_settings(CELERY_TASK_ALWAYS_EAGER=False)
class WhoQueuedTheTaskTests(GrantAuditCase):
    """A worker finds the person in the message. These tests run it by hand."""

    def setUp(self):
        super().setUp()
        self.broker = celery_app.connection_for_write()
        self.addCleanup(self.broker.release)
        self.queue = self.broker.SimpleQueue(celery_app.conf.task_default_queue)
        self.queue.clear()
        # A task run by hand leaves its person behind, as in a worker.
        self.enterContext(acting_for(None))

    def work(self):
        """What a worker process does with the next message."""
        message = self.queue.get(timeout=5)
        message.ack()
        args, kwargs, _embed = message.payload
        trace_task(
            celery_app.tasks[message.headers["task"]],
            message.headers["id"],
            args,
            kwargs,
            request={
                **message.headers,
                "is_eager": False,
                "delivery_info": message.delivery_info,
            },
            app=celery_app,
        )

    def test_the_person_travels_from_task_to_task(self):
        with audit.actor(self.owner):
            share_corpus.delay(self.corpus.pk, self.colleague.pk, then=self.partner.pk)
        self.work()
        self.work()
        self.assertEqual(
            events(self.corpus, actor=self.owner),
            [("grant", "colleague", "read"), ("grant", "partner", "read")],
        )

    def test_the_next_task_does_not_inherit_the_person(self):
        with audit.actor(self.owner):
            share_corpus.delay(self.corpus.pk, self.colleague.pk)
        share_corpus.delay(self.corpus.pk, self.partner.pk)
        self.work()
        self.work()
        self.assertEqual(
            events(self.corpus, actor=None), [("grant", "partner", "read")]
        )

    def test_an_eager_task_belongs_to_its_caller(self):
        with audit.actor(self.owner):
            share_corpus.apply((self.corpus.pk, self.colleague.pk))
            self.assertEqual(audit.current_actor(), self.owner)
        self.assertEqual(actors(self.corpus), {"owner"})


@pytest.mark.serial
class WhoIsConnectedTests(TransactionTestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="owner")
        self.colleague = User.objects.create_user(username="colleague")
        self.corpus = Corpus.objects.create(title="Deals", creator=self.owner)

    def test_requests_on_an_async_server(self):
        """The event loop passes on who acts, and hangs if it has to look that up."""
        browser = Client()
        browser.force_login(self.colleague)
        browser.cookies[settings.CSRF_COOKIE_NAME] = secret = "c" * 32
        cookies = "; ".join(f"{k}={v.value}" for k, v in browser.cookies.items())

        async def create(title, **headers):
            query = f'mutation {{ createCorpus(title: "{title}") {{ ok }} }}'
            app: Any = get_asgi_application()
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://localhost"
            ) as client:
                return await client.post(
                    "/graphql/", json={"query": query}, headers=headers
                )

        for name, headers in (
            ("owner", {"Authorization": f"Bearer {get_token(self.owner)}"}),
            ("colleague", {"Cookie": cookies, "X-CSRFToken": secret}),
        ):
            with self.subTest(name):
                response = asyncio.run(create(name, **headers))
                self.assertEqual(response.status_code, 200, response.text)
                self.assertTrue(response.json()["data"]["createCorpus"]["ok"])
                self.assertEqual(actors(Corpus.objects.get(title=name)), {name})

    def test_a_worker_upload_names_the_worker(self):
        account = WorkerAccount.create_with_user(name="scanner", creator=self.owner)
        token, _ = CorpusAccessToken.create_token(
            worker_account=account, corpus=self.corpus
        )
        upload = WorkerDocumentUpload.objects.create(
            corpus_access_token=token,
            corpus=self.corpus,
            file=_make_fake_pdf(),
            metadata=_make_metadata(),
        )

        def after_the_commit(upload_id, document_id):
            document = Document.objects.get(pk=document_id)
            set_permissions_for_obj_to_user(self.colleague, document, [P.READ])

        task = "opencontractserver.worker_uploads.tasks._dispatch_thumbnail"
        with patch(task, side_effect=after_the_commit) as dispatched:
            process_pending_uploads.apply().get()
        upload.refresh_from_db()
        self.assertEqual(upload.status, "COMPLETED", upload.error_message)
        dispatched.assert_called_once()
        rows = AuditEvent.objects.filter(content_type__model="document")
        self.assertIn("colleague", {row.principal_repr for row in rows})
        self.assertEqual({row.actor for row in rows}, {account.user})

    def test_a_socket_names_its_user(self):
        async def talk():
            socket = WebsocketCommunicator(SharingConsumer.as_asgi(), "/")
            socket.scope["user"] = self.owner
            self.assertTrue((await socket.connect())[0])
            await socket.receive_from()  # AUTH_OK
            await socket.send_to(json.dumps([self.corpus.pk, self.colleague.pk]))
            self.assertEqual(await socket.receive_from(), "shared")
            await socket.disconnect()

        asyncio.run(talk())
        self.assertEqual(actors(self.corpus), {"owner"})

    def test_mcp_names_the_user_of_the_token(self):
        from opencontractserver.mcp import server

        thread = Conversation.objects.create(
            title="Terms",
            creator=self.owner,
            chat_with_corpus=self.corpus,
            conversation_type="thread",
        )
        call = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "create_thread_message",
                "arguments": {
                    "corpus_slug": self.corpus.slug,
                    "thread_id": thread.pk,
                    "content": "Agreed",
                },
            },
        }

        async def post():
            transport = httpx.ASGITransport(app=server.create_mcp_asgi_app())
            async with httpx.AsyncClient(
                transport=transport, base_url="http://localhost"
            ) as client:
                return await client.post(
                    "/mcp",
                    json=call,
                    headers={
                        "Accept": "application/json, text/event-stream",
                        "Authorization": f"Bearer {get_token(self.owner)}",
                    },
                )

        # A session manager works only in the event loop that it was started in.
        with (
            patch.object(server, "session_manager", None),
            patch.object(server, "lifespan_manager", server.MCPLifespanManager()),
        ):
            response = asyncio.run(post())
        self.assertEqual(response.status_code, 200, response.text)
        message = thread.chat_messages.first()
        self.assertIsNotNone(message, response.text)
        self.assertEqual(actors(message), {"owner"})

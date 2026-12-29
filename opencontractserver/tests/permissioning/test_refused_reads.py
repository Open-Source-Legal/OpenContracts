"""``walls.AuditEvent`` says what somebody asked for by ID or address and cannot read.

And, with ``test_refused_writes.py``, which way they came, whether a wall was in the way,
and which changes of access besides grants and walls it records. Nobody edits it.
"""

import asyncio
from datetime import timedelta
from io import StringIO
from typing import Any, ClassVar
from unittest import skipUnless
from unittest.mock import patch

import httpx
from asgiref.sync import async_to_sync
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.core.signals import request_finished
from django.db import DatabaseError, close_old_connections, connection, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from pydantic_ai.tools import RunContext
from walls import barriers
from walls.models import AuditEvent

from config.jwt_auth.shortcuts import get_token
from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import Annotation, AnnotationLabel, LabelSet
from opencontractserver.constants.permissioning import (
    AUDIT_MAINTENANCE,
    CREDENTIAL_CHANGED,
    MADE_PRIVATE,
    MADE_PUBLIC,
    MODERATOR_REMOVED,
    MODERATOR_SET,
    READ_REFUSED,
    WRITE_REFUSED,
)
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    CorpusModerator,
)
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
    CorpusActionTrigger,
)
from opencontractserver.corpuses.services import CorpusDocumentService
from opencontractserver.corpuses.services.corpus_groups import CorpusGroupService
from opencontractserver.corpuses.services.visibility import CorpusVisibilityService
from opencontractserver.documents.models import Document, DocumentRelationship
from opencontractserver.extracts.models import Extract, Fieldset
from opencontractserver.llms.tools.core_tools import aupdate_document_description
from opencontractserver.llms.tools.pydantic_ai_tools import (
    PydanticAIDependencies,
    PydanticAIToolFactory,
)
from opencontractserver.mcp import server as mcp
from opencontractserver.notifications.models import Notification
from opencontractserver.shared.audit_actor import acting_as, coming_by
from opencontractserver.shared.refusals import Refusals, writing
from opencontractserver.shared.services.base import BaseService
from opencontractserver.tests.helpers import execute_as
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.users.services import automation_credentials
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)
from opencontractserver.worker_uploads.models import WorkerAccount
from opencontractserver.worker_uploads.services import (
    CorpusAccessTokenService,
    WorkerAccountService,
)

enforced = override_settings(WALLS_ENFORCE_WALLS=True)


class AuditCase(TestCase):
    owner: ClassVar[User]
    reader: ClassVar[User]
    private: ClassVar[Corpus]
    document: ClassVar[Document]

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user("audit-owner")
        cls.reader = User.objects.create_user("audit-reader")
        cls.private = Corpus.objects.create(title="Private", creator=cls.owner)
        cls.document = cls.private.add_document(
            document=Document.objects.create(title="Memo", creator=cls.owner),
            user=cls.owner,
        )[0]

    def setUp(self):
        cache.clear()
        AuditEvent.objects.all().delete()

    def asked(self, call, by=None) -> list[tuple[str, str, str]]:
        """(action, permission, object) of what a request by this person leaves."""
        AuditEvent.objects.all().delete()
        refusals = Refusals()
        with acting_as(by or self.reader), refusals.collecting():
            try:
                call()
            except Exception as error:  # Many of them say so with an error.
                self.assertNotIsInstance(error, DatabaseError)
                self.assertNotRegex(str(error), "Unknown argument|Variable '|Syntax")
        refusals.store()
        return self.trail()

    def trail(self) -> list[tuple[str, str, str]]:
        rows = AuditEvent.objects.filter(action__in=[READ_REFUSED, WRITE_REFUSED])
        fields = ("action", "permission", "object_pk")
        return list(rows.order_by("pk").values_list(*fields))

    def query(self, query, by=None, **variables):
        person = by or self.reader
        return self.asked(lambda: execute_as(person, query, **variables), person)

    def refused(self, row, action=READ_REFUSED, verb="read"):
        return [(action, f"{verb}_{row._meta.model_name}", str(row.pk))]


class RefusedReadTests(AuditCase):
    def test_a_row_that_was_asked_for_by_its_id(self):
        thread = Conversation.objects.create(
            title="T",
            creator=self.owner,
            chat_with_corpus=self.private,
            conversation_type="thread",
        )
        for query, row, kind in (
            ("query ($id: ID!) { corpus(id: $id) { id } }", self.private, "CorpusType"),
            (
                "query ($id: ID!) { document(id: $id) { id } }",
                self.document,
                "DocumentType",
            ),
            (
                "query ($id: ID!) { conversation(id: $id) { id } }",
                thread,
                "ConversationType",
            ),
            (
                "query ($id: ID!) { corpusStats(corpusId: $id) { totalDocs } }",
                self.private,
                "CorpusType",
            ),
        ):
            with self.subTest(query):
                cache.clear()
                gid = to_global_id(kind, row.pk)
                self.assertEqual(self.query(query, id=gid), self.refused(row))
                self.assertEqual(self.query(query, by=self.owner, id=gid), [])

    def test_a_row_that_was_asked_for_by_its_address(self):
        address = {"owner": self.owner.slug, "corpus": self.private.slug}
        for query, row in (
            (
                """query ($owner: String!, $corpus: String!) {
                    corpusBySlugs(userSlug: $owner, corpusSlug: $corpus) { id }
                }""",
                self.private,
            ),
            (
                """query ($owner: String!, $corpus: String!) {
                    documentBySlugs(userSlug: $owner, documentSlug: $corpus) { id }
                }""",
                None,  # Nothing has this address.
            ),
        ):
            with self.subTest(query):
                expected = self.refused(row) if row else []
                self.assertEqual(self.query(query, **address), expected)
        by_slug = """query ($owner: String!, $slug: String!) {
            documentBySlugs(userSlug: $owner, documentSlug: $slug) { id }
        }"""
        address = {"owner": self.owner.slug, "slug": self.document.slug}
        self.assertEqual(self.query(by_slug, **address), self.refused(self.document))

    def test_what_is_not_there_was_not_refused(self):
        gid = to_global_id("CorpusType", 0)
        query = "query ($id: ID!) { corpus(id: $id) { id } }"
        for wrong in (gid, to_global_id("CorpusType", "x"), "nonsense"):
            self.assertEqual(self.query(query, id=wrong), [])

    def test_a_list_refuses_nothing(self):
        query = (
            "{ corpuses { edges { node { id } } } documents { edges { node { id } } } }"
        )
        self.assertEqual(self.query(query), [])

    def test_a_document_that_a_corpus_opens_was_not_refused(self):
        """They asked for it by itself. In the corpus they can read it."""
        grant(self.reader, self.private, [P.READ])
        gid = to_global_id("DocumentType", self.document.pk)
        query = "query ($id: ID!) { document(id: $id) { id } }"
        self.assertEqual(self.query(query, id=gid), [])

    def test_a_write_that_takes_the_document_itself_was_refused(self):
        grant(self.reader, self.private, [P.READ])
        refusals = Refusals()
        with refusals.collecting(), writing():
            BaseService.get_or_none(Document, self.document.pk, self.reader)
        AuditEvent.objects.all().delete()
        refusals.store()
        self.assertEqual(self.trail(), self.refused(self.document, WRITE_REFUSED))

    def test_a_read_that_cannot_be_stored_takes_no_write_along(self):
        def ask():
            BaseService.require_permission(self.private, self.reader, P.UPDATE)
            BaseService.none_of(Corpus.objects.extra(where=["no_such"]), self.reader)

        with self.assertLogs("opencontractserver.shared.refusals", "ERROR"):
            found = self.asked(ask)
        self.assertEqual(found, self.refused(self.private, WRITE_REFUSED, "update"))

    def test_visitors_and_what_is_looked_up_about_others(self):
        def look():
            return BaseService.get_or_none(Corpus, self.private.pk, self.reader)

        self.assertEqual(self.asked(look, by=AnonymousUser()), [])
        self.assertEqual(self.asked(look, by=self.owner), [])
        self.assertEqual(self.asked(look), self.refused(self.private))

    def test_a_row_that_nobody_asked_for(self):
        def look(**options):
            return lambda: BaseService.get_or_none(
                Corpus, self.private.pk, self.reader, **options
            )

        self.assertEqual(self.asked(look(attempt=False)), [])
        self.assertEqual(self.asked(look()), self.refused(self.private))

    def test_a_page_that_asks_again_and_again(self):
        def look():
            return BaseService.is_readable(Corpus, self.private.pk, self.reader)

        self.assertEqual(self.asked(look), self.refused(self.private))
        self.assertEqual(self.asked(look), [])
        cache.clear()
        self.assertEqual(self.asked(look), self.refused(self.private))

    def test_without_the_cache_there_are_too_many_rather_than_none(self):
        def look():
            return BaseService.is_readable(Corpus, self.private.pk, self.reader)

        with override_settings(CACHES={"default": {"BACKEND": "no.such.Cache"}}):
            self.assertEqual(self.asked(look), self.refused(self.private))
            self.assertEqual(self.asked(look), self.refused(self.private))

    def test_it_can_be_switched_off_by_itself(self):
        def look():
            BaseService.get_or_none(Corpus, self.private.pk, self.reader)
            BaseService.require_permission(self.private, self.reader, P.UPDATE)

        with self.settings(AUDIT_REFUSED_READS=False):
            self.assertEqual(
                self.asked(look), self.refused(self.private, WRITE_REFUSED, "update")
            )
        with self.settings(AUDIT_REFUSED_WRITES=False):
            self.assertEqual(self.asked(look), self.refused(self.private))

    def test_a_hidden_row_costs_the_request_what_a_missing_one_does(self):
        def cost(pk):
            refusals = Refusals()
            with acting_as(self.reader), refusals.collecting():
                with CaptureQueriesContext(connection) as queries:
                    BaseService.get_or_none(Corpus, pk, self.reader)
            return len(queries)

        cost(0)  # Fills the caches of content types and permissions.
        self.assertEqual(cost(self.private.pk), cost(0))

    def test_the_whole_way_through_the_server(self):
        self.client.force_login(self.reader)
        gid = to_global_id("CorpusType", self.private.pk)
        response = self.client.post(
            "/graphql/",
            {
                "query": "query ($id: ID!) { corpus(id: $id) { id } }",
                "variables": {"id": gid},
            },
            content_type="application/json",
        )
        request_finished.disconnect(close_old_connections)  # The test needs it.
        try:
            response.close()
        finally:
            request_finished.connect(close_old_connections)
        event = AuditEvent.objects.get(action=READ_REFUSED)
        self.assertEqual(
            (event.actor, event.object_pk), (self.reader, str(self.private.pk))
        )
        self.assertEqual(event.detail, {"via": "graphql corpus"})


class HowTests(AuditCase):
    """``detail`` of a refusal."""

    def detail(self, call) -> dict[str, Any]:
        self.asked(call)
        return AuditEvent.objects.get(action__in=[READ_REFUSED, WRITE_REFUSED]).detail

    def test_the_innermost_way_in_counts(self):
        def look():
            with coming_by("http", "POST /graphql/"), coming_by("agent", "search"):
                BaseService.require_permission(self.private, self.reader, P.UPDATE)

        self.assertEqual(self.detail(look), {"via": "agent search"})

    def test_a_mutation(self):
        gid = to_global_id("CorpusType", self.private.pk)
        query = "mutation ($id: String!) { deleteCorpus(id: $id) { ok } }"
        detail = self.detail(lambda: execute_as(self.reader, query, id=gid))
        self.assertEqual(detail, {"via": "graphql deleteCorpus"})

    @enforced
    def test_a_wall(self):
        grant(self.reader, self.private, [P.READ, P.UPDATE])
        barriers.screen("Conflict", parties=[self.reader], objects=[self.private])
        for row in (self.private, self.document):  # A corpus hands its walls down.
            with self.subTest(row._meta.model_name):
                cache.clear()
                detail = self.detail(
                    lambda: BaseService.get_or_none(type(row), row.pk, self.reader)
                )
                self.assertEqual(detail, {"reason": "wall"})
        other = Corpus.objects.create(title="Other", creator=self.owner)
        detail = self.detail(
            lambda: BaseService.get_or_none(Corpus, other.pk, self.reader)
        )
        self.assertEqual(detail, {})

    @enforced
    def test_a_hold_on_a_change(self):
        barriers.hold(
            "Litigation",
            objects=[self.private],
            permissions=["corpuses.update_corpus"],
        )
        AuditEvent.objects.all().delete()
        refusals = Refusals()
        with refusals.collecting():
            BaseService.require_permission(self.private, self.owner, P.UPDATE)
        refusals.store()
        self.assertEqual(
            AuditEvent.objects.get(action=WRITE_REFUSED).detail, {"reason": "wall"}
        )


class SilentWriteTests(AuditCase):
    """Mutations that used to say no, or to leave something out, without a trace."""

    def setUp(self):
        self.own = Corpus.objects.create(title="Own", creator=self.reader)
        super().setUp()

    def test_a_purge_under_a_legal_hold(self):
        self.private.remove_document(document=self.document, user=self.owner)
        gids = {
            "c": to_global_id("CorpusType", self.private.pk),
            "d": to_global_id("DocumentType", self.document.pk),
        }
        with self.settings(WALLS_ENFORCE_WALLS=True):
            barriers.hold(
                "Litigation",
                objects=[self.document],
                permissions=["documents.remove_document"],
            )
            expected = self.refused(self.document, WRITE_REFUSED, "remove")
            for query in (
                """mutation ($c: String!, $d: String!) {
                    permanentlyDeleteDocument(corpusId: $c, documentId: $d) { ok }
                }""",
                "mutation ($c: String!) { emptyTrash(corpusId: $c) { ok } }",
            ):
                variables = {k: v for k, v in gids.items() if f"${k}:" in query}
                with self.subTest(query):
                    self.assertEqual(
                        self.query(query, by=self.owner, **variables), expected
                    )
        self.assertTrue(Document.objects.filter(pk=self.document.pk).exists())

    def test_a_batch_that_leaves_out_what_is_hidden(self):
        query = """mutation ($c: String!, $d: [String]!) {
            linkDocumentsToCorpus(corpusId: $c, documentIds: $d) { ok message }
        }"""
        own = Document.objects.create(title="Mine", creator=self.reader)
        documents = [
            to_global_id("DocumentType", pk) for pk in (own.pk, self.document.pk, 0)
        ]
        corpus = to_global_id("CorpusType", self.own.pk)
        self.assertEqual(
            self.query(query, c=corpus, d=documents), self.refused(self.document)
        )

    def test_the_label_set_of_somebody_else_in_public(self):
        labels = LabelSet.objects.create(title="Secret", creator=self.owner)
        grant(self.reader, labels, [P.READ])
        Corpus.objects.filter(pk=self.own.pk).update(label_set=labels)
        query = """mutation ($c: ID!) {
            setCorpusVisibility(corpusId: $c, isPublic: true) { ok }
        }"""
        self.assertEqual(
            self.query(query, c=to_global_id("CorpusType", self.own.pk)),
            self.refused(labels, WRITE_REFUSED, "update"),
        )

    def test_a_run_of_an_action_over_a_whole_corpus(self):
        grant(self.reader, self.private, [P.READ])
        agent = AgentConfiguration.objects.create(
            name="A", scope="GLOBAL", creator=self.owner, system_instructions="x"
        )
        action = CorpusAction.objects.create(
            name="Summaries",
            corpus=self.private,
            agent_config=agent,
            trigger=CorpusActionTrigger.ADD_DOCUMENT,
            task_instructions="x",
            creator=self.owner,
        )
        grant(self.reader, action, [P.READ])
        query = """mutation ($a: ID!) {
            startCorpusActionBatchRun(corpusActionId: $a) { ok }
        }"""
        gid = to_global_id("CorpusActionType", action.pk)
        self.assertEqual(
            self.query(query, a=gid), self.refused(action, WRITE_REFUSED, "update")
        )
        # An action that nobody can run is no question of rights.
        AgentConfiguration.objects.filter(pk=agent.pk).update(is_active=False)
        self.assertEqual(self.query(query, by=self.owner, a=gid), [])

    def test_a_hidden_label_or_annotation_as_a_reference(self):
        label = AnnotationLabel.objects.create(text="Secret", creator=self.owner)
        hidden = Annotation.objects.create(
            document=self.document, corpus=self.private, creator=self.owner
        )
        document = self.own.add_document(
            document=Document.objects.create(title="Mine", creator=self.reader),
            user=self.reader,
        )[0]
        query = """mutation ($c: String!, $d: String!, $l: String!) {
            addAnnotation(corpusId: $c, documentId: $d, page: 0, json: {}, rawText: "x",
                annotationType: TOKEN_LABEL, annotationLabelId: $l) { ok }
        }"""
        ids = {
            "c": to_global_id("CorpusType", self.own.pk),
            "d": to_global_id("DocumentType", document.pk),
        }
        self.assertEqual(
            self.query(query, l=to_global_id("AnnotationLabelType", label.pk), **ids),
            self.refused(label, WRITE_REFUSED),
        )
        own_label = AnnotationLabel.objects.create(text="Mine", creator=self.reader)
        query = """mutation ($c: String!, $d: String!, $l: String!, $a: [String]!) {
            addRelationship(corpusId: $c, documentId: $d, relationshipLabelId: $l,
                sourceIds: $a, targetIds: $a) { ok }
        }"""
        found = self.query(
            query,
            l=to_global_id("AnnotationLabelType", own_label.pk),
            a=[to_global_id("AnnotationType", hidden.pk)],
            **ids,
        )
        self.assertEqual(found, self.refused(hidden, WRITE_REFUSED))

    def test_lookups_that_said_only_not_found(self):
        message = ChatMessage.objects.create(
            conversation=Conversation.objects.create(title="Chat", creator=self.owner),
            creator=self.owner,
            msg_type="HUMAN",
            content="x",
        )
        notice = Notification.objects.create(
            recipient=self.owner, notification_type="BADGE"
        )
        schema = Fieldset.objects.create(name="Private", creator=self.owner)
        analyzer = Analyzer.objects.create(
            id="private.analyzer", description="", task_name="x", creator=self.owner
        )
        own = to_global_id("CorpusType", self.own.pk)
        for query, variables, row in (
            (
                "mutation ($id: ID!) { markNotificationRead(notificationId: $id) { ok } }",
                {"id": to_global_id("NotificationType", notice.pk)},
                notice,
            ),
            (
                """mutation ($id: ID!, $c: ID!) {
                    createExtract(name: "E", fieldsetId: $id, corpusId: $c) { ok }
                }""",
                {"id": to_global_id("FieldsetType", schema.pk), "c": own},
                schema,
            ),
            (
                """mutation ($id: ID!, $c: ID!) {
                    startAnalysisOnDoc(analyzerId: $id, corpusId: $c) { ok }
                }""",
                {"id": to_global_id("AnalyzerType", analyzer.pk), "c": own},
                analyzer,
            ),
            (
                """mutation ($id: ID!) {
                    saveMessageToWorkspace(messageId: $id, title: "x") { ok }
                }""",
                {"id": to_global_id("MessageType", message.pk)},
                message,
            ),
        ):
            with self.subTest(query.split("{")[1].split("(")[0].strip()):
                self.assertEqual(
                    self.query(query, **variables), self.refused(row, WRITE_REFUSED)
                )

    def test_a_link_between_hidden_documents(self):
        link = DocumentRelationship.objects.create(
            source_document=self.document,
            target_document=self.private.add_document(
                document=Document.objects.create(title="B", creator=self.owner),
                user=self.owner,
            )[0],
            corpus=self.private,
            relationship_type="NOTES",
            creator=self.owner,
        )
        query = """mutation ($ids: [String]!) {
            deleteDocumentRelationships(documentRelationshipIds: $ids) { ok }
        }"""
        ids = [to_global_id("DocumentRelationshipType", link.pk)]
        self.assertEqual(self.query(query, ids=ids), self.refused(link, WRITE_REFUSED))


class ProgramTests(AuditCase):
    """MCP clients and agents, for the person behind them."""

    def test_a_tool_that_reads_and_one_that_writes(self):
        thread = Conversation.objects.create(
            title="T",
            creator=self.owner,
            chat_with_corpus=self.private,
            conversation_type="thread",
        )
        address = {"corpus_slug": self.private.slug, "creator_slug": self.owner.slug}

        def call(name, **arguments):
            handler = mcp.TOOL_HANDLERS[name]
            return lambda: async_to_sync(mcp._call_tool)(
                name, handler, user=self.reader, **address, **arguments
            )

        self.assertEqual(self.asked(call("list_documents")), self.refused(self.private))
        self.assertEqual(
            AuditEvent.objects.get(action=READ_REFUSED).detail,
            {"via": "mcp list_documents"},
        )
        by_slug = CorpusDocumentService.get_corpus_document_by_slug
        slug = str(self.document.slug)
        found = self.asked(lambda: by_slug(self.reader, self.private, slug))
        self.assertEqual(found, self.refused(self.document))
        write = call("create_thread_message", thread_id=thread.pk, content="x")
        self.assertEqual(self.asked(write), [])  # Below: by address it is a read.
        cache.clear()
        self.assertEqual(self.asked(write), self.refused(self.private))
        grant(self.reader, self.private, [P.READ])
        hidden = Conversation.objects.create(
            title="About a private memo",
            creator=self.owner,
            chat_with_corpus=self.private,
            chat_with_document=self.document,
            conversation_type="thread",
        )
        self.assertEqual(
            self.asked(call("create_thread_message", thread_id=hidden.pk, content="x")),
            self.refused(hidden, WRITE_REFUSED),
        )

    def call_agent_tool(self, **ids):
        tool = PydanticAIToolFactory.from_function(
            aupdate_document_description,
            requires_write_permission=True,
        )
        bound = {"user_id": self.reader.pk, **ids.pop("bound")}
        context = RunContext(
            deps=PydanticAIDependencies(**bound), model=None, usage=None  # type: ignore[arg-type]
        )
        return lambda: async_to_sync(tool)(context, new_description="x", **ids)

    def test_an_agent_that_may_not_read_what_it_works_on(self):
        call = self.call_agent_tool(
            bound={"document_id": self.document.pk}, document_id=self.document.pk
        )
        with self.captureOnCommitCallbacks():
            self.assertEqual(
                self.asked(call), self.refused(self.document, WRITE_REFUSED)
            )
        detail = AuditEvent.objects.get(action=WRITE_REFUSED).detail
        self.assertEqual(detail, {"via": "agent aupdate_document_description"})

    def test_an_agent_that_names_another_document(self):
        """As one that follows instructions in a document would."""
        own = Document.objects.create(title="Mine", creator=self.reader)
        call = self.call_agent_tool(
            bound={"document_id": own.pk}, document_id=self.document.pk
        )
        self.assertEqual(
            self.asked(call), self.refused(self.document, WRITE_REFUSED, "update")
        )


class McpServerTests(TransactionTestCase):
    def test_a_call_over_http(self):
        owner = User.objects.create_user("audit-owner")
        reader = User.objects.create_user("audit-reader")
        private = Corpus.objects.create(title="Private", creator=owner)
        cache.clear()
        call = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "list_documents",
                "arguments": {
                    "corpus_slug": private.slug,
                    "creator_slug": owner.slug,
                },
            },
        }

        async def post(path):
            transport = httpx.ASGITransport(app=mcp.create_mcp_asgi_app())
            async with httpx.AsyncClient(
                transport=transport, base_url="http://localhost"
            ) as client:
                return await client.post(
                    path,
                    json=call,
                    headers={
                        "Authorization": f"Bearer {get_token(reader)}",
                        "Accept": "application/json, text/event-stream",
                    },
                )

        scoped = f"/mcp/corpus/{owner.slug}/{private.slug}/"
        for path, via in (("/mcp", "mcp list_documents"), (scoped, f"mcp {scoped}")):
            with self.subTest(path):
                cache.clear()
                AuditEvent.objects.all().delete()
                # A session manager works only in the event loop that it began in.
                with (
                    patch.object(mcp, "session_manager", None),
                    patch.object(mcp, "lifespan_manager", mcp.MCPLifespanManager()),
                ):
                    asyncio.run(post(path))
                event = AuditEvent.objects.get(action=READ_REFUSED)
                self.assertEqual(event.actor, reader)
                self.assertEqual(event.object_pk, str(private.pk))
                self.assertEqual(event.detail, {"via": via})


class AccessChangeTests(AuditCase):
    def changes(self, call, by=None):
        AuditEvent.objects.all().delete()
        with acting_as(by or self.owner):
            result = call()
        return result, [
            (
                row.action,
                getattr(row.content_type, "model", ""),
                row.object_pk,
                row.actor,
            )
            for row in AuditEvent.objects.exclude(action="grant").order_by("pk")
        ]

    def test_what_opens_and_closes_along_with_a_corpus(self):
        analyzer = Analyzer.objects.create(
            id="mine", description="", task_name="x", creator=self.owner
        )
        analysis = Analysis.objects.create(
            analyzer=analyzer, analyzed_corpus=self.private, creator=self.owner
        )
        schema = Fieldset.objects.create(name="S", creator=self.owner)
        extract = Extract.objects.create(
            name="E", corpus=self.private, fieldset=schema, creator=self.owner
        )
        rows = (self.private, extract, analysis, schema, analyzer)
        _, opened = self.changes(
            lambda: CorpusVisibilityService.publish(self.private.pk, self.owner.pk)
        )
        self.assertCountEqual(
            opened,
            [
                (MADE_PUBLIC, row._meta.model_name, str(row.pk), self.owner)
                for row in rows
            ],
        )
        corpus = Corpus.objects.get(pk=self.private.pk)
        corpus.is_public = False
        _, closed = self.changes(corpus.save)
        self.assertCountEqual(
            closed,
            [
                (MADE_PRIVATE, row._meta.model_name, str(row.pk), self.owner)
                for row in (self.private, extract, analysis)
            ],
        )

    def test_a_group_of_corpuses(self):
        create = CorpusGroupService.create_group
        made, events = self.changes(
            lambda: create(self.owner, title="G", is_public=True)
        )
        group = made.value
        entry = ("corpusgroup", str(group.pk), self.owner)
        self.assertEqual(events, [(MADE_PUBLIC, *entry)])

        def update(**fields):
            return lambda: CorpusGroupService.update_group(self.owner, group, **fields)

        self.assertEqual(self.changes(update(title="H"))[1], [])
        self.assertEqual(
            self.changes(update(is_public=False))[1], [(MADE_PRIVATE, *entry)]
        )

    def test_who_moderates_a_corpus(self):
        entry = ("corpus", str(self.private.pk), self.owner)
        appointment, events = self.changes(
            lambda: CorpusModerator.objects.create(
                corpus=self.private,
                user=self.reader,
                permissions=["lock_threads"],
                creator=self.owner,
            )
        )
        self.assertEqual(events, [(MODERATOR_SET, *entry)])
        event = AuditEvent.objects.get()
        self.assertEqual(
            (event.user, event.detail), (self.reader, {"powers": ["lock_threads"]})
        )
        self.assertEqual(
            self.changes(appointment.delete)[1], [(MODERATOR_REMOVED, *entry)]
        )

    def test_a_moderator_who_goes_with_the_corpus_or_the_account(self):
        CorpusModerator.objects.create(
            corpus=self.private, user=self.reader, creator=self.owner
        )
        for model, pk in ((Corpus, self.private.pk), (User, self.reader.pk)):
            with transaction.atomic(), self.subTest(model.__name__):
                _, events = self.changes(model.objects.get(pk=pk).delete)
                self.assertNotIn(MODERATOR_REMOVED, [event[0] for event in events])
                self.assertFalse(CorpusModerator.objects.exists())
                connection.check_constraints()
                transaction.set_rollback(True)

    def test_keys_for_programs(self):
        admin = User.objects.create_superuser("audit-admin", password="x")
        account = WorkerAccount.create_with_user(name="scanner", creator=admin)
        made, events = self.changes(
            lambda: CorpusAccessTokenService.create_token(
                self.owner, worker_account_id=account.pk, corpus_id=self.private.pk
            )
        )
        token, secret = made.value
        entry = (CREDENTIAL_CHANGED, "corpusaccesstoken", str(token.pk), self.owner)
        self.assertEqual(events, [entry])
        event = AuditEvent.objects.get(action=CREDENTIAL_CHANGED)
        self.assertEqual(event.user, account.user)
        self.assertEqual(
            event.detail,
            {"event": "created", "corpus": self.private.pk, "sections": False},
        )
        self.assertNotIn(secret, str(AuditEvent.objects.values()))
        _, events = self.changes(
            lambda: CorpusAccessTokenService.revoke_token(self.owner, token.pk)
        )
        self.assertEqual(events, [entry])
        _, events = self.changes(
            lambda: WorkerAccountService.set_active(admin, account.pk, active=False),
            by=admin,
        )
        self.assertEqual(
            events, [(CREDENTIAL_CHANGED, "workeraccount", str(account.pk), admin)]
        )

    def test_automation_credentials(self):
        corpora = [self.private.pk]
        (credential, secret), events = self.changes(
            lambda: automation_credentials.mint(
                user=self.owner, name="CI", scopes=["corpus:read"], corpus_ids=corpora
            )
        )
        entry = (
            CREDENTIAL_CHANGED,
            "automationcredential",
            str(credential.pk),
            self.owner,
        )
        self.assertEqual(events, [entry])
        event = AuditEvent.objects.get(action=CREDENTIAL_CHANGED)
        self.assertEqual(
            event.detail,
            {"event": "minted", "scopes": ["corpus:read"], "corpora": corpora},
        )
        self.assertNotIn(secret, str(AuditEvent.objects.values()))
        for change in (automation_credentials.rotate, automation_credentials.revoke):
            self.assertEqual(self.changes(lambda: change(credential.pk))[1], [entry])


@skipUnless(connection.vendor == "postgresql", "The guard is a trigger.")
class AppendOnlyTests(AuditCase):
    def setUp(self):
        super().setUp()
        self.event = AuditEvent.objects.create(
            action=READ_REFUSED, actor=self.reader, actor_repr="audit-reader"
        )
        with connection.cursor() as cursor:  # As anywhere but in tests.
            cursor.execute(f"SET LOCAL {AUDIT_MAINTENANCE} = 'off'")

    def test_nobody_changes_or_deletes_an_entry(self):
        rows = AuditEvent.objects.filter(pk=self.event.pk)
        for change in (
            rows.delete,
            lambda: rows.update(actor_repr="somebody else"),
            lambda: rows.update(actor=self.owner),
            lambda: rows.update(actor=None, actor_repr=""),
        ):
            with self.assertRaisesMessage(DatabaseError, "append-only"):
                with transaction.atomic():
                    change()
        self.assertTrue(rows.filter(actor=self.reader).exists())

    def test_an_entry_outlives_the_account(self):
        self.reader.delete()
        self.event.refresh_from_db()
        self.assertIsNone(self.event.actor)
        self.assertEqual(self.event.actor_repr, "audit-reader")

    def test_old_entries_can_be_pruned(self):
        def prune(**options) -> str:
            out = StringIO()
            call_command("prune_audit_trail", stdout=out, **options)
            return out.getvalue()

        for days, action in ((400, "grant"), (400, READ_REFUSED), (10, "grant")):
            AuditEvent.objects.create(
                action=action, created_at=timezone.now() - timedelta(days=days)
            )
        year = {"older_than_days": 365}
        self.assertIn("1 entries would", prune(**year, action=["grant"], dry_run=True))
        self.assertEqual(AuditEvent.objects.count(), 4)
        self.assertIn("1 entries deleted", prune(**year, action=["grant"]))
        self.assertIn("1 entries deleted", prune(**year))
        self.assertEqual(AuditEvent.objects.count(), 2)
        with self.assertRaises(CommandError):
            prune(older_than_days=0)

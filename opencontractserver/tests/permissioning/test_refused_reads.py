"""``walls.AuditEvent`` says what somebody asked for by ID or address and cannot read.

And, with ``test_refused_writes.py``, which way they came, whether a wall was in the way,
and which changes of access besides grants and walls it records. Nobody edits it.
"""

import asyncio
import json
from datetime import timedelta
from io import StringIO
from threading import Thread
from time import monotonic, sleep
from typing import Any, ClassVar
from unittest import skipUnless
from unittest.mock import patch

import httpx
from asgiref.sync import async_to_sync, sync_to_async
from channels.db import database_sync_to_async
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.core.signals import request_finished
from django.db import DatabaseError, close_old_connections, connection, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from pydantic_ai.tools import RunContext
from rest_framework.test import APIClient
from walls import barriers
from walls.models import AuditEvent

from config.jwt_auth.shortcuts import get_token
from config.websocket.consumers.thread_updates import ThreadUpdatesConsumer
from config.websocket.middleware import WS_AUTH_SUBPROTOCOL, JWTAuthMiddleware
from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.analyzer.views import _create_analysis_notification
from opencontractserver.annotations.models import (
    Annotation,
    AnnotationLabel,
    LabelSet,
    Relationship,
)
from opencontractserver.annotations.services.label_service import LabelService
from opencontractserver.badges.models import Badge, UserBadge
from opencontractserver.constants.permissioning import (
    AUDIT_MAINTENANCE,
    AUDIT_PRUNED,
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
    Artifact,
    Corpus,
    CorpusAction,
    CorpusActionTrigger,
    CorpusFolder,
    CorpusGroup,
)
from opencontractserver.corpuses.services import CorpusDocumentService, CorpusService
from opencontractserver.corpuses.services.corpus_groups import CorpusGroupService
from opencontractserver.corpuses.services.visibility import CorpusVisibilityService
from opencontractserver.document_imports.models import (
    ChunkedUploadKind,
    ChunkedUploadSession,
)
from opencontractserver.document_imports.services import (
    _get_owned_session,
    get_chunked_session_status,
)
from opencontractserver.documents.models import (
    Document,
    DocumentPath,
    DocumentRelationship,
)
from opencontractserver.enrichment.services.authority_permissions import (
    may_use_llm_tier,
)
from opencontractserver.extracts.models import Extract, Fieldset
from opencontractserver.llms.exceptions import (
    AgentRunStopped,
    ToolConfirmationRequired,
)
from opencontractserver.llms.tools.core_tools import aupdate_document_description
from opencontractserver.llms.tools.core_tools.links import create_markdown_link
from opencontractserver.llms.tools.moderation_tools import (
    get_message_content,
    get_thread_context,
)
from opencontractserver.llms.tools.pydantic_ai_tools import (
    PydanticAIDependencies,
    PydanticAIToolFactory,
)
from opencontractserver.mcp import server as mcp
from opencontractserver.notifications.models import Notification
from opencontractserver.shared import refusals as refusals_module
from opencontractserver.shared.audit_actor import acting_as, coming_by
from opencontractserver.shared.refusals import Refusals
from opencontractserver.shared.services.base import BaseService
from opencontractserver.tasks.corpus_tasks import process_thread_corpus_action
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.websocket_communicator import WebsocketCommunicator
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.users.services import automation_credentials
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)
from opencontractserver.worker_uploads.models import CorpusAccessToken, WorkerAccount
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

    def test_an_address_in_a_corpus_refuses_the_document_that_it_names(self):
        """Another one there has the same slug. Only the named one was asked for."""
        other, *_ = self.private.add_document(
            document=Document.objects.create(title="Memo", creator=self.owner),
            user=User.objects.create_user("audit-colleague"),
        )
        Document.objects.filter(pk=other.pk).update(slug=self.document.slug)
        grant(self.reader, self.private, [P.READ])
        barriers.screen("Conflict", [self.reader], [self.document, other])
        query = """query ($owner: String!, $corpus: String!, $slug: String!,
                          $creator: String, $version: Int) {
            documentInCorpusBySlugs(
                userSlug: $owner, corpusSlug: $corpus, documentSlug: $slug
                documentCreatorSlug: $creator, versionNumber: $version
            ) { id }
        }"""
        both = [*self.refused(self.document), *self.refused(other)]
        for creator, expected in (
            (self.owner.slug, self.refused(self.document)),
            (other.creator.slug, self.refused(other)),
            (self.reader.slug, []),
            (None, both),
        ):
            for version in (None, 1):
                with (
                    self.subTest(creator=creator, version=version),
                    override_settings(WALLS_ENFORCE_WALLS=True),
                ):
                    cache.clear()
                    found = self.query(
                        query,
                        owner=self.owner.slug,
                        corpus=self.private.slug,
                        slug=self.document.slug,
                        creator=creator,
                        version=version,
                    )
                    self.assertCountEqual(found, expected)

    def test_the_messages_of_a_thread_that_is_open(self):
        """Nothing is looked up afterwards, and nobody is said to have been refused who got
        an answer."""
        thread = Conversation.objects.create(title="T", creator=self.reader)
        ChatMessage.objects.create(
            conversation=thread, creator=self.reader, msg_type="HUMAN", content="x"
        )
        gid = to_global_id("ConversationType", thread.pk)
        refusals = Refusals()
        with acting_as(self.reader), refusals.collecting():
            execute_as(
                self.reader, f'{{ chatMessages(conversationId: "{gid}") {{ id }} }}'
            )
        with self.assertNumQueries(0):
            refusals.store()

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

    def test_what_comes_along_with_something_that_they_can_read(self):
        """Nobody asked for the corpus of a thread, or whether a notice may name it."""
        thread = Conversation.objects.create(
            title="Mine", creator=self.reader, chat_with_corpus=self.private
        )
        other = Conversation.objects.create(
            title="Theirs", creator=self.owner, chat_with_corpus=self.private
        )
        message = ChatMessage.objects.create(
            conversation=other, creator=self.reader, msg_type="HUMAN", content="x"
        )
        badge = Badge.objects.create(
            name="B",
            description="x",
            icon="Award",
            badge_type="CORPUS",
            corpus=self.private,
            creator=self.owner,
        )
        analysis = Analysis.objects.create(
            analyzer=Analyzer.objects.create(
                id="notice.analyzer", description="", task_name="x", creator=self.owner
            ),
            analyzed_corpus=self.private,
            creator=self.reader,
        )
        self.assertEqual(get_thread_context(thread.pk, self.reader.pk)["id"], thread.pk)
        for ask in (
            lambda: process_thread_corpus_action.apply(
                args=[self.private.pk, thread.pk, self.reader.pk]
            ),
            lambda: get_thread_context(thread.pk, self.reader.pk),
            lambda: get_message_content(message.pk, self.reader.pk),
            lambda: create_markdown_link("conversation", thread.pk, self.reader.pk),
            lambda: UserBadge.objects.create(user=self.reader, badge=badge),
            lambda: _create_analysis_notification(analysis, True),
        ):
            self.assertEqual(self.asked(ask), [])

    def test_a_message_of_their_own_in_a_thread_that_they_lost(self):
        """They save the message, and did not ask for the thread or its corpus."""
        lost = Conversation.objects.create(
            title="Theirs",
            creator=self.owner,
            chat_with_corpus=self.private,
            conversation_type="thread",
        )
        kept = Conversation.objects.create(
            title="Mine", creator=self.reader, chat_with_corpus=self.private
        )
        for thread in (lost, kept):
            with self.subTest(thread.title):
                message = ChatMessage.objects.create(
                    conversation=thread,
                    creator=self.reader,
                    msg_type="HUMAN",
                    content="x",
                )
                answer = {}

                def save():
                    answer.update(
                        execute_as(
                            self.reader,
                            """mutation ($id: ID!) {
                                saveMessageToWorkspace(messageId: $id) { ok message }
                            }""",
                            id=to_global_id("MessageType", message.pk),
                        )
                    )

                self.assertEqual(self.asked(save), [])
                self.assertTrue(answer["saveMessageToWorkspace"]["ok"], answer)

    def test_a_refused_write_says_that_it_was_not_readable_either(self):
        def ask():
            BaseService.get_or_none(Corpus, self.private.pk, self.reader)
            BaseService.get_or_none(Corpus, self.private.pk, self.reader, P.UPDATE)

        self.assertEqual(
            self.asked(ask), self.refused(self.private, WRITE_REFUSED, "update")
        )

    def test_the_list_in_the_admin(self):
        AuditEvent.objects.create(
            action=READ_REFUSED, detail={"via": "mcp <b>x</b>", "reason": "wall"}
        )
        admin = User.objects.create_superuser("audit-admin", password="x")
        self.client.force_login(admin)
        page = self.client.get("/admin/walls/auditevent/")
        self.assertContains(page, "mcp &lt;b&gt;x&lt;/b&gt;")
        self.assertContains(page, "field-reason")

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

        nowhere = {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": "redis://127.0.0.1:1/0",
            # As in production: Redis that is down answers ``None`` and raises nothing.
            "OPTIONS": {"IGNORE_EXCEPTIONS": True},
        }
        for broken in ({"BACKEND": "no.such.Cache"}, nowhere):
            with self.subTest(broken), override_settings(CACHES={"default": broken}):
                self.assertEqual(self.asked(look), self.refused(self.private))
                self.assertEqual(self.asked(look), self.refused(self.private))

    def test_what_was_not_stored_is_news_the_next_time(self):
        others = [
            Corpus.objects.create(title=f"Decoy {i}", creator=self.owner)
            for i in range(2)
        ]

        def look(*corpora):
            return lambda: [
                BaseService.get_or_none(Corpus, corpus.pk, self.reader)
                for corpus in corpora
            ]

        with (
            patch("opencontractserver.shared.refusals.MAX_REFUSALS_AT_ONCE", 2),
            self.assertLogs("opencontractserver.shared.refusals", "WARNING") as log,
        ):
            self.assertEqual(len(self.asked(look(*others, self.private))), 2)
        self.assertIn("1 more refusals", log.output[0])
        # Nobody hides behind decoys.
        self.assertEqual(self.asked(look(self.private)), self.refused(self.private))

        cache.clear()
        broken = patch.object(
            AuditEvent.objects, "bulk_create", side_effect=DatabaseError("down")
        )
        with broken, self.assertLogs("opencontractserver.shared.refusals", "ERROR"):
            self.assertEqual(self.asked(look(self.private)), [])
        self.assertEqual(self.asked(look(self.private)), self.refused(self.private))

    def test_a_script_that_rolls_back_and_tries_again(self):
        rows = AuditEvent.objects.filter(action=READ_REFUSED)
        with acting_as(self.reader):
            with transaction.atomic():
                BaseService.get_or_none(Corpus, self.private.pk, self.reader)
                self.assertEqual(rows.count(), 1)
                transaction.set_rollback(True)
            BaseService.get_or_none(Corpus, self.private.pk, self.reader)
        self.assertEqual(rows.count(), 1)

    def test_an_agent_does_not_hide_behind_its_person(self):
        def look():
            BaseService.get_or_none(Corpus, self.private.pk, self.reader)

        def agent():
            with coming_by("agent", "list_documents"):
                look()

        for ask in (look, agent):
            self.assertEqual(self.asked(ask), self.refused(self.private))
            self.assertEqual(self.asked(ask), [])

    def test_a_slug_that_several_owners_use(self):
        """It says so, because the person may have meant either."""
        other = Corpus.objects.create(
            title="Private",
            slug=self.private.slug,
            creator=User.objects.create(username="o"),
        )

        def look(owner=None):
            CorpusService.get_by_slug(self.reader, str(self.private.slug), owner)

        self.assertCountEqual(
            self.asked(look), [*self.refused(self.private), *self.refused(other)]
        )
        self.assertEqual(
            [event.detail for event in AuditEvent.objects.all()], [{"one_of": 2}] * 2
        )
        cache.clear()
        exact = self.asked(lambda: look(self.owner.slug))
        self.assertEqual(exact, self.refused(self.private))
        self.assertEqual(AuditEvent.objects.get().detail, {})

    def test_a_slug_that_more_owners_use_than_one_request_can_record(self):
        for number in range(3):
            Corpus.objects.create(
                title="Private",
                slug=self.private.slug,
                creator=User.objects.create(username=f"o{number}"),
            )
        with (
            patch("opencontractserver.shared.refusals.MAX_REFUSALS_AT_ONCE", 2),
            self.assertLogs("opencontractserver.shared.refusals", "WARNING") as log,
        ):
            self.asked(
                lambda: CorpusService.get_by_slug(self.reader, str(self.private.slug))
            )
        self.assertEqual(
            [event.detail for event in AuditEvent.objects.all()], [{"one_of": 4}] * 2
        )
        self.assertIn("2 more refusals", log.output[0])

    @enforced
    def test_a_document_in_a_corpus_that_is_open(self):
        """What the document viewer asks for."""
        query = """query ($id: ID!, $corpus: ID!) {
            document(id: $id, corpusId: $corpus) { id }
        }"""
        ids = {
            "id": to_global_id("DocumentType", self.document.pk),
            "corpus": to_global_id("CorpusType", self.private.pk),
        }
        self.assertCountEqual(
            self.query(query, **ids),
            [*self.refused(self.document), *self.refused(self.private)],
        )
        grant(self.reader, self.private, [P.READ])
        cache.clear()
        self.assertEqual(self.query(query, **ids), [])
        barriers.screen("Conflict", parties=[self.reader], objects=[self.document])
        self.assertEqual(self.query(query, **ids), self.refused(self.document))
        self.assertEqual(AuditEvent.objects.get().detail["reason"], "wall")

    def test_views_of_something_that_was_named_by_its_id(self):
        thread = Conversation.objects.create(
            title="T",
            creator=self.owner,
            chat_with_corpus=self.private,
            conversation_type="thread",
        )
        folder = CorpusFolder.objects.create(
            name="F", corpus=self.private, creator=self.owner
        )
        schema = Fieldset.objects.create(name="S", creator=self.owner)
        extract = Extract.objects.create(name="E", fieldset=schema, creator=self.owner)
        corpus = to_global_id("CorpusType", self.private.pk)
        document = to_global_id("DocumentType", self.document.pk)
        both = [*self.refused(self.document), *self.refused(self.private)]
        in_corpus = f'documentId: "{document}", corpusId: "{corpus}"'
        gid = to_global_id("ExtractType", extract.pk)
        for query, expected in (
            (
                f'corpusFolder(id: "{to_global_id("CorpusFolderType", folder.pk)}")',
                self.refused(self.private),
            ),
            (
                f'compareExtracts(extractAId: "{gid}", extractBId: "{gid}")',
                self.refused(extract),
            ),
            (
                "chatMessages(conversationId: "
                f'"{to_global_id("ConversationType", thread.pk)}")',
                self.refused(thread),
            ),
            (f"documentMetadataDatacells({in_corpus})", both),
            (f"metadataCompletionStatusV2({in_corpus})", both),
            (f"documentCorpusActions({in_corpus})", both),
            (f"pageAnnotations({in_corpus})", both),
            (f"bulkDocAnnotationsInCorpus({in_corpus})", both),
            (f'corpusArtifacts(corpusId: "{corpus}")', self.refused(self.private)),
        ):
            with self.subTest(query):
                query = f"{{ {query} {{ __typename }} }}"
                cache.clear()
                self.assertCountEqual(self.query(query), expected)
                self.assertEqual(self.query(query, by=self.owner), [])

    @enforced
    def test_the_readiness_of_a_document(self):
        client = APIClient()
        client.force_authenticate(self.reader)

        def look(query=""):
            cache.clear()
            url = f"/api/readiness/documents/{self.document.pk}/{query}"
            return self.asked(lambda: client.get(url))

        in_corpus = f"?corpus={self.private.pk}"
        self.assertEqual(look(), self.refused(self.document))
        self.assertEqual(look(in_corpus), self.refused(self.private))
        grant(self.reader, self.private, [P.READ])
        self.assertEqual(look(in_corpus), [])
        barriers.screen("Conflict", parties=[self.reader], objects=[self.document])
        self.assertEqual(look(in_corpus), self.refused(self.document))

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
    def test_a_wall_around_the_matter_of_an_annotation(self):
        """It has no wall of its own."""
        grant(self.reader, self.private, [P.READ])
        grant(self.reader, self.document, [P.READ])
        about = {"corpus": self.private, "creator": self.owner}
        annotation = Annotation.objects.create(
            document=self.document, raw_text="x", **about
        )
        relationship = Relationship.objects.create(document=self.document, **about)
        other = self.private.add_document(
            document=Document.objects.create(title="Annex", creator=self.owner),
            user=self.owner,
        )[0]
        grant(self.reader, other, [P.READ])
        link = DocumentRelationship.objects.create(
            source_document=self.document,
            target_document=other,
            relationship_type="NOTES",
            **about,
        )
        rows = (annotation, relationship, link)

        def look():
            for row in rows:
                BaseService.get_or_none(type(row), row.pk, self.reader)

        self.assertEqual(self.asked(look), [])
        barriers.screen("Conflict", parties=[self.reader], objects=[self.private])
        self.assertEqual(len(self.asked(look)), len(rows))
        for event in AuditEvent.objects.filter(action=READ_REFUSED):
            self.assertEqual(event.detail, {"reason": "wall"})

    @enforced
    def test_a_wall_around_the_run_that_made_an_annotation(self):
        grant(self.reader, self.private, [P.READ])
        analysis = Analysis.objects.create(
            analyzer=Analyzer.objects.create(
                id="source.analyzer", description="", task_name="x", creator=self.owner
            ),
            analyzed_corpus=self.private,
            creator=self.owner,
        )
        grant(self.reader, analysis, [P.READ])
        annotation = Annotation.objects.create(
            document=self.document,
            corpus=self.private,
            raw_text="x",
            creator=self.owner,
            created_by_analysis=analysis,
        )

        def look():
            BaseService.get_or_none(Annotation, annotation.pk, self.reader)

        self.assertEqual(self.asked(look), [])
        barriers.screen("Conflict", parties=[self.reader], objects=[analysis])
        self.assertEqual(self.asked(look), self.refused(annotation))
        detail = AuditEvent.objects.get(action=READ_REFUSED).detail
        self.assertEqual(detail, {"reason": "wall"})

    @enforced
    def test_a_document_in_the_trash_behind_a_wall(self):
        grant(self.reader, self.private, [P.READ])
        self.private.remove_document(document=self.document, user=self.owner)
        barriers.screen("Conflict", parties=[self.reader], objects=[self.document])

        def look(**options):
            return lambda: CorpusDocumentService.get_corpus_document_by_slug(
                self.reader, self.private, str(self.document.slug), **options
            )

        self.assertEqual(self.asked(look()), [])  # It is not in the corpus.
        self.assertEqual(
            self.asked(look(include_deleted=True)), self.refused(self.document)
        )

    @enforced
    def test_a_document_behind_a_wall_that_shares_its_slug(self):
        """Only asking for the one that is hidden, by its creator, is refused."""
        grant(self.reader, self.private, [P.READ])
        other = User.objects.create_user(username="other-writer")
        twin = Document.objects.create(
            title="Twin", slug=self.document.slug, creator=other
        )
        DocumentPath.objects.create(
            document=twin,
            corpus=self.private,
            creator=other,
            path="/twin",
            version_number=1,
        )
        barriers.screen("Conflict", parties=[self.reader], objects=[self.document])

        def look(creator_slug):
            return lambda: CorpusDocumentService.get_corpus_document_by_slug(
                self.reader,
                self.private,
                str(self.document.slug),
                creator_slug=creator_slug,
            )

        self.assertEqual(self.asked(look(self.owner.slug)), self.refused(self.document))
        for creator_slug in (None, other.slug, "nobody"):
            with self.subTest(creator_slug=creator_slug):
                self.assertEqual(self.asked(look(creator_slug)), [])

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

    def test_a_change_of_something_that_was_named_by_its_address(self):
        artifact = Artifact.objects.create(
            corpus=self.private, creator=self.owner, template="scatter", title="A"
        )
        query = """mutation ($slug: String!) {
            updateArtifact(slug: $slug, title: "B") { ok }
        }"""
        for _ in range(2):
            self.assertEqual(
                self.query(query, slug=artifact.slug),
                self.refused(artifact, WRITE_REFUSED, "update"),
            )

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
            self.query(query, c=corpus, d=documents),
            self.refused(self.document, WRITE_REFUSED),
        )

    def test_batches_of_other_kinds(self):
        """They succeed, and say nothing of what they left out."""
        own = Document.objects.create(title="Mine", creator=self.reader)
        schema = Fieldset.objects.create(name="S", creator=self.reader)
        extract = Extract.objects.create(name="E", fieldset=schema, creator=self.reader)
        analyzer = Analyzer.objects.create(
            id="audit.analyzer", description="", task_name="x", creator=self.owner
        )
        analysis = Analysis.objects.create(
            analyzer=analyzer, analyzed_corpus=self.private, creator=self.owner
        )
        documents = [
            to_global_id("DocumentType", row.pk) for row in (own, self.document)
        ]
        corpus = to_global_id("CorpusType", self.own.pk)
        in_extract = {"e": to_global_id("ExtractType", extract.pk), "d": documents}
        for query, variables, left_out in (
            (
                """mutation ($e: ID!, $d: [ID]!) {
                    addDocsToExtract(extractId: $e, documentIds: $d) { ok }
                }""",
                in_extract,
                self.document,
            ),
            (
                """mutation ($e: ID!, $d: [ID]!) {
                    removeDocsFromExtract(extractId: $e, documentIdsToRemove: $d) { ok }
                }""",
                in_extract,
                self.document,
            ),
            (
                """mutation ($c: String!, $d: [String]!) {
                    removeDocumentsFromCorpus(corpusId: $c, documentIdsToRemove: $d) { ok }
                }""",
                {"c": corpus, "d": documents},
                self.document,
            ),
            (
                """mutation ($c: String!, $a: [String!]) {
                    exportCorpus(corpusId: $c, exportFormat: OPEN_CONTRACTS_V2,
                        analysesIds: $a) { ok }
                }""",
                {"c": corpus, "a": [to_global_id("AnalysisType", analysis.pk)]},
                analysis,
            ),
        ):
            with self.subTest(query.split("{")[1].split("(")[0].strip()):
                cache.clear()
                self.assertEqual(
                    self.query(query, **variables),
                    self.refused(left_out, WRITE_REFUSED),
                )
        cache.clear()
        create = CorpusGroupService.create_group
        self.assertEqual(
            self.asked(
                lambda: create(self.reader, title="G", corpus_pks=[self.private.pk])
            ),
            self.refused(self.private, WRITE_REFUSED),
        )

    def test_who_may_read_something_and_not_change_it(self):
        label = AnnotationLabel.objects.create(text="Used", creator=self.reader)
        Annotation.objects.create(
            document=self.document,
            corpus=self.private,
            annotation_label=label,
            creator=self.owner,
        )
        session = ChunkedUploadSession.objects.create(
            creator=self.owner,
            kind=ChunkedUploadKind.DOCUMENT,
            filename="x.pdf",
            total_size=1,
            chunk_size=1,
            total_chunks=1,
        )
        for ask, expected in (
            (
                lambda: LabelService.require_change(self.reader, label.pk, P.UPDATE),
                self.refused(label, WRITE_REFUSED, "update"),
            ),
            (
                lambda: _get_owned_session(self.reader, session.pk),
                self.refused(session, WRITE_REFUSED, "update"),
            ),
            (
                lambda: get_chunked_session_status(
                    user=self.reader, upload_id=session.pk
                ),
                [],
            ),
            (
                lambda: may_use_llm_tier(self.reader, True),
                [(WRITE_REFUSED, "use_analyzer", "")],
            ),
        ):
            with self.subTest(expected):
                self.assertEqual(self.asked(ask), expected)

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
        self.assertCountEqual(
            found, [*self.refused(self.private), *self.refused(self.document)]
        )
        write = call("create_thread_message", thread_id=thread.pk, content="x")
        for _ in range(2):  # Each one counts, also right after a read.
            self.assertEqual(
                self.asked(write), self.refused(self.private, WRITE_REFUSED)
            )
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
        self.assertEqual(
            AuditEvent.objects.get(action=WRITE_REFUSED).detail,
            {"via": "mcp create_thread_message"},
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

    def test_an_agent_that_stops_to_ask_its_person(self):
        """Nothing is refused yet."""
        own = Document.objects.create(title="Mine", creator=self.reader)

        async def look_and_change(document_id: int) -> str:
            """Look for something hidden first."""
            await sync_to_async(BaseService.get_or_none)(
                Corpus, self.private.pk, self.reader
            )
            raise stop

        tool = PydanticAIToolFactory.from_function(
            look_and_change, requires_write_permission=True
        )
        deps = PydanticAIDependencies(user_id=self.reader.pk, document_id=own.pk)
        context = RunContext(deps=deps, model=None, usage=None)  # type: ignore[arg-type]
        for stop, action in (
            (ToolConfirmationRequired("x", {}), READ_REFUSED),
            (AgentRunStopped("x"), READ_REFUSED),
            (ValueError("x"), WRITE_REFUSED),
        ):
            with self.subTest(type(stop).__name__):
                cache.clear()
                self.assertEqual(
                    self.asked(
                        lambda: async_to_sync(tool)(context, document_id=own.pk)
                    ),
                    self.refused(self.private, action),
                )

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

    def test_calls_over_sse(self):
        """The request that carries a call is over before the tool runs."""
        owner = User.objects.create_user("audit-owner")
        reader = User.objects.create_user("audit-reader")
        private = Corpus.objects.create(title="Private", creator=owner)
        cache.clear()
        AuditEvent.objects.all().delete()
        app = mcp.create_mcp_asgi_app()
        address = {"corpus_slug": private.slug, "creator_slug": owner.slug}
        events: asyncio.Queue[bytes] = asyncio.Queue()

        def scope(method, path, query=b""):
            return {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": method,
                "scheme": "http",
                "path": path,
                "raw_path": path.encode(),
                "root_path": "",
                "query_string": query,
                "headers": [
                    (b"authorization", f"Bearer {get_token(reader)}".encode()),
                    (b"host", b"localhost"),
                    (b"content-type", b"application/json"),
                ],
                "client": ("127.0.0.1", 1),
                "server": ("localhost", 80),
            }

        async def session():
            closed = asyncio.Event()
            seen = b""

            async def disconnect():
                await closed.wait()
                return {"type": "http.disconnect"}

            async def keep(message):
                await events.put(message.get("body", b""))

            async def until(needle):
                nonlocal seen
                while needle not in seen:
                    seen += await asyncio.wait_for(events.get(), 20)

            async def post(message):
                body = json.dumps({"jsonrpc": "2.0", **message}).encode()

                async def receive():
                    return {"type": "http.request", "body": body, "more_body": False}

                async def ignore(_):
                    pass

                await app(scope("POST", path, query.encode()), receive, ignore)

            async def call(number, name, **arguments):
                params = {"name": name, "arguments": {**address, **arguments}}
                await post({"id": number, "method": "tools/call", "params": params})
                await until(f'"id":{number}'.encode())

            stream = asyncio.ensure_future(app(scope("GET", "/sse"), disconnect, keep))
            try:
                await until(b"session_id=")
                await until(b"\r\n\r\n")
                endpoint = seen.decode().split("data: ")[1].split()[0]
                path, query = endpoint.split("?")
                client = {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "x", "version": "1"},
                }
                await post({"id": 1, "method": "initialize", "params": client})
                await until(b'"id":1')
                await post({"method": "notifications/initialized"})
                await call(2, "list_documents")
                await call(3, "create_thread_message", thread_id=1, content="x")
                loop = asyncio.get_running_loop()
                storing = [
                    each for each in refusals_module._storing if each.get_loop() is loop
                ]
                await asyncio.gather(*storing)
            finally:
                closed.set()
                await asyncio.gather(stream, return_exceptions=True)

        asyncio.run(session())
        self.assertEqual(
            list(
                AuditEvent.objects.order_by("pk").values_list(
                    "action", "actor", "object_pk", "detail__via"
                )
            ),
            [
                (READ_REFUSED, reader.pk, str(private.pk), "mcp list_documents"),
                (
                    WRITE_REFUSED,
                    reader.pk,
                    str(private.pk),
                    "mcp create_thread_message",
                ),
            ],
        )


class SocketTests(TransactionTestCase):
    """Of somebody who loses the corpus while a socket is open."""

    def setUp(self):
        self.owner = User.objects.create_user("audit-owner")
        self.reader = User.objects.create_user("audit-reader")
        self.corpus = Corpus.objects.create(title="Private", creator=self.owner)
        self.thread = Conversation.objects.create(
            creator=self.owner,
            chat_with_corpus=self.corpus,
            conversation_type="thread",
        )
        grant(self.reader, self.corpus, [P.READ])

    def after_losing_it(self, use) -> list[Any]:
        token = get_token(self.reader)

        def lose():
            grant(self.reader, self.corpus, [])
            cache.clear()
            AuditEvent.objects.all().delete()

        async def session():
            socket = WebsocketCommunicator(
                JWTAuthMiddleware(ThreadUpdatesConsumer.as_asgi()),
                f"/ws/thread-updates/?conversation_id={self.thread.pk}",
                subprotocols=[WS_AUTH_SUBPROTOCOL, token],
            )
            self.assertTrue((await socket.connect())[0])
            while (await socket.receive_json_from())["type"] != "CONNECTED":
                pass
            await database_sync_to_async(lose)()
            await use(socket)
            while (await socket.receive_output(timeout=5))["type"] != "websocket.close":
                pass
            await socket.wait()

        async_to_sync(session)()
        rows = AuditEvent.objects.filter(action=READ_REFUSED)
        return list(rows.values_list("actor", "object_pk", "detail__via"))

    def test_who_sends_something(self):
        async def send(socket):
            await socket.send_json_to({"type": "ping"})

        self.assertEqual(
            self.after_losing_it(send),
            [(self.reader.pk, str(self.thread.pk), "socket ThreadUpdatesConsumer")],
        )

    def test_who_does_nothing(self):
        async def wait(socket):
            pass

        with patch("config.websocket.auth_handshake._AUTH_RECHECK_INTERVAL_SEC", 0.3):
            self.assertEqual(self.after_losing_it(wait), [])


@skipUnless(connection.vendor == "postgresql", "SQLite locks the whole database.")
class SimultaneousChangeTests(TransactionTestCase):
    def test_two_who_revoke_a_token_at_once(self):
        owner = User.objects.create_user("audit-owner")
        token, _ = CorpusAccessToken.create_token(
            worker_account=WorkerAccount.create_with_user(name="scanner"),
            corpus=Corpus.objects.create(title="Private", creator=owner),
        )
        AuditEvent.objects.all().delete()
        answers = []

        def revoke():
            try:
                answers.append(CorpusAccessTokenService.revoke_token(owner, token.pk))
            finally:
                connection.close()

        def is_waiting() -> bool:
            """For the lock that this transaction holds."""
            with connection.cursor() as cursor:
                cursor.execute(
                    """SELECT count(*) FROM pg_locks
                    WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"""
                )
                return bool(cursor.fetchone()[0])

        second = Thread(target=revoke)
        try:
            with transaction.atomic():
                answers.append(CorpusAccessTokenService.revoke_token(owner, token.pk))
                second.start()
                deadline = monotonic() + 20
                while not (waits := is_waiting()) and monotonic() < deadline:
                    sleep(0.05)
        finally:
            second.join(20)
        self.assertTrue(waits)
        self.assertEqual([answer.ok for answer in answers], [True, True])
        event = AuditEvent.objects.get(action=CREDENTIAL_CHANGED)
        self.assertEqual(event.detail["event"], "deactivated")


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

    def test_a_group_that_somebody_else_has_just_opened(self):
        """A change of the title does not close it again without an entry."""
        group = CorpusGroup.objects.create(title="G", creator=self.owner)
        stale = CorpusGroup.objects.get(pk=group.pk)
        CorpusGroupService.update_group(self.owner, group, is_public=True)

        def update(**fields):
            return lambda: CorpusGroupService.update_group(self.owner, stale, **fields)

        self.assertEqual(self.changes(update(title="H"))[1], [])
        group.refresh_from_db()
        self.assertEqual((group.title, group.is_public), ("H", True))
        stale.is_public = False
        self.assertEqual(
            [event[0] for event in self.changes(update(is_public=False))[1]],
            [MADE_PRIVATE],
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

    def test_a_moderator_whose_appointment_changes_or_does_not(self):
        appointment = CorpusModerator.objects.create(
            corpus=self.private, user=self.reader, creator=self.owner
        )
        self.assertEqual(self.changes(appointment.save)[1], [])
        appointment.permissions = ["lock_threads"]
        entry = ("corpus", str(self.private.pk), self.owner)

        def save_something_else():
            appointment.save(update_fields=["creator"])

        self.assertEqual(self.changes(save_something_else)[1], [])
        self.assertEqual(self.changes(appointment.save)[1], [(MODERATOR_SET, *entry)])
        appointment.user = self.owner
        self.assertEqual(
            self.changes(appointment.save)[1],
            [(MODERATOR_REMOVED, *entry), (MODERATOR_SET, *entry)],
        )
        events = AuditEvent.objects.order_by("pk")
        self.assertEqual([each.user for each in events], [self.reader, self.owner])

    def test_a_moderator_who_was_appointed_by_an_account_that_is_deleted(self):
        def by_queryset(account):
            return User.objects.filter(pk=account.pk).delete()

        for delete_account in (User.delete, by_queryset):
            with transaction.atomic():
                former = User.objects.create_user("former")
                CorpusModerator.objects.create(
                    corpus=self.private, user=self.reader, creator=former
                )
                events = self.changes(lambda: delete_account(former))[1]
                self.assertFalse(CorpusModerator.objects.exists())
                transaction.set_rollback(True)
            self.assertIn(
                (MODERATOR_REMOVED, "corpus", str(self.private.pk), self.owner), events
            )

    def test_somebody_who_appointed_a_moderator_deletes_their_own_account(self):
        former = User.objects.create_user("former")
        CorpusModerator.objects.create(
            corpus=self.private, user=self.reader, creator=former
        )
        own = Corpus.objects.create(title="Goes too", creator=former)
        CorpusModerator.objects.create(corpus=own, user=self.reader, creator=former)
        name = str(former)
        self.changes(former.delete, by=User.objects.get(pk=former.pk))
        connection.check_constraints()  # Which a commit does.
        event = AuditEvent.objects.get(action=MODERATOR_REMOVED)
        self.assertEqual(event.object_pk, str(self.private.pk))
        self.assertEqual((event.actor, event.actor_repr), (None, name))
        self.assertEqual(event.user, self.reader)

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
        made, events = self.changes(
            lambda: WorkerAccountService.create_worker_account(admin, name="scanner"),
            by=admin,
        )
        account = made.value
        of_account = (CREDENTIAL_CHANGED, "workeraccount", str(account.pk), admin)
        self.assertIn(of_account, events)
        event = AuditEvent.objects.get(action=CREDENTIAL_CHANGED)
        self.assertEqual(
            event.detail,
            {"event": "created", "is_active": True, "user_id": account.user_id},
        )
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
            {
                "event": "created",
                "corpus_id": self.private.pk,
                "worker_account_id": account.pk,
                "is_active": True,
                "expires_at": None,
                "can_push_authority_sections": False,
            },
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
        self.assertEqual(events, [of_account])

    def test_a_key_that_opens_something_else_from_now_on(self):
        account = WorkerAccount.create_with_user(name="scanner", creator=self.owner)
        token, _ = CorpusAccessToken.create_token(
            worker_account=account,
            corpus=self.private,
            expires_at="2030-01-01T00:00:00Z",  # type: ignore[arg-type]
        )
        other = Corpus.objects.create(title="Other", creator=self.owner)
        token.corpus = other
        self.assertEqual(len(self.changes(token.save)[1]), 1)
        detail = AuditEvent.objects.get().detail
        self.assertEqual(detail, {"event": "changed", "corpus_id": other.pk})
        token.is_active = False
        self.changes(lambda: token.save(update_fields=["rate_limit_per_minute"]))
        self.assertFalse(AuditEvent.objects.exists())  # It is still active.
        token.corpus = self.private
        self.changes(lambda: token.save(update_fields=["is_active"]))
        detail = AuditEvent.objects.get().detail  # The corpus was not saved.
        self.assertEqual(detail, {"event": "deactivated", "corpus_id": other.pk})
        account.user = self.reader
        self.changes(account.save)
        event = AuditEvent.objects.get()
        self.assertEqual(event.user, self.reader)
        self.assertEqual(event.detail, {"event": "changed", "user_id": self.reader.pk})

    def test_keys_for_programs_in_the_admin(self):
        admin = User.objects.create_superuser("audit-admin", password="x")
        self.client.force_login(admin)
        account = WorkerAccount.create_with_user(name="scanner", creator=admin)
        AuditEvent.objects.all().delete()
        base = f"/admin/worker_uploads/workeraccount/{account.pk}"
        form = {"name": "scanner", "user": account.user_id, "creator": admin.pk}

        def last():
            events = AuditEvent.objects.filter(action=CREDENTIAL_CHANGED)
            event = events.order_by("pk").last()
            return event and (event.detail["event"], event.actor)

        response = self.client.post(f"{base}/change/", {**form, "is_active": "on"})
        self.assertEqual(response.status_code, 302)
        self.assertIsNone(last())  # Nothing has changed.
        self.client.post(f"{base}/change/", form)
        self.assertEqual(last(), ("deactivated", admin))
        self.client.post(f"{base}/delete/", {"post": "yes"})
        self.assertFalse(WorkerAccount.objects.exists())
        self.assertEqual(last(), ("deleted", admin))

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
        said = AuditEvent.objects.filter(action=AUDIT_PRUNED).order_by("pk")
        self.assertEqual(
            [(each.detail["entries"], each.detail["actions"]) for each in said],
            [(1, ["grant"]), (1, None)],
        )
        self.assertEqual(AuditEvent.objects.exclude(action=AUDIT_PRUNED).count(), 2)
        with self.assertRaises(CommandError):
            prune(older_than_days=0)

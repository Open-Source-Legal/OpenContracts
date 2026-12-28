"""Ethical walls through OpenContracts' own authorization stack.

The Django-Walls repository tests the library. These tests cover the
integration with OpenContracts: the choke points in
``shared/services/authorization`` (``authorized`` and ``can_access``), the
corpus-to-document cascade, the surfaces built on them (managers, services,
mentions, search, GraphQL), and the ``WALLS_ENFORCE_WALLS`` switch that keeps
all of it dormant by default.
"""

from contextlib import suppress
from datetime import timedelta
from typing import Any, ClassVar
from unittest.mock import patch

from asgiref.sync import async_to_sync
from celery import shared_task
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group
from django.core.exceptions import EmptyResultSet
from django.db import connection
from django.db.models import Q
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from walls import barriers
from walls.models import AuditEvent, Wall

from config.graphql.views import GraphQLView
from opencontractserver.analyzer.models import Analysis
from opencontractserver.annotations.models import (
    Annotation,
    AnnotationLabel,
    Note,
    Relationship,
)
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import CorpusDocumentService
from opencontractserver.documents.models import Document, DocumentRelationship
from opencontractserver.documents.services import DocumentRelationshipService
from opencontractserver.extracts.models import Datacell, Extract
from opencontractserver.llms.tools.core_tools.notes import (
    aget_notes_for_document_corpus,
    asearch_document_notes,
)
from opencontractserver.llms.vector_stores.core_conversation_vector_stores import (
    CoreChatMessageVectorStore,
    VectorSearchQuery,
)
from opencontractserver.pipeline.utils import get_default_embedder_path
from opencontractserver.shared.request_memo import answering, current_scope
from opencontractserver.shared.services.authorization import ethical_walls
from opencontractserver.shared.services.authorization.annotations import document_rows
from opencontractserver.shared.services.authorization.corpuses import readable_paths
from opencontractserver.shared.services.authorization.mentions import (
    mentionable_corpuses,
    mentionable_documents,
)
from opencontractserver.shared.services.authorization.standard import authorized
from opencontractserver.shared.services.base import BaseService
from opencontractserver.tests import embedding_fixtures
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

User = get_user_model()

enforced = override_settings(WALLS_ENFORCE_WALLS=True)


class EthicalWallCase(TestCase):
    """A matter (corpus) with one document, an annotation and a thread.

    ``owner`` created everything. ``colleague`` and ``conflicted`` were both
    given full access. ``stranger`` was given nothing.
    """

    owner: ClassVar[Any]
    colleague: ClassVar[Any]
    conflicted: ClassVar[Any]
    stranger: ClassVar[Any]
    matter: ClassVar[Corpus]
    other_matter: ClassVar[Corpus]
    document: ClassVar[Document]
    other_document: ClassVar[Document]
    annotation: ClassVar[Annotation]
    thread: ClassVar[Conversation]

    @classmethod
    def setUpTestData(cls) -> None:
        cls.owner = User.objects.create_user(username="wall-owner")
        cls.colleague = User.objects.create_user(username="wall-colleague")
        cls.conflicted = User.objects.create_user(username="wall-conflicted")
        cls.stranger = User.objects.create_user(username="wall-stranger")

        cls.matter = Corpus.objects.create(title="Acme v. Beta", creator=cls.owner)
        cls.other_matter = Corpus.objects.create(title="Unrelated", creator=cls.owner)
        source = Document.objects.create(title="Complaint", creator=cls.owner)
        cls.document, _, _ = cls.matter.add_document(document=source, user=cls.owner)
        other_source = Document.objects.create(title="Lease", creator=cls.owner)
        cls.other_document, _, _ = cls.other_matter.add_document(
            document=other_source, user=cls.owner
        )
        label = AnnotationLabel.objects.create(
            text="clause", label_type="TOKEN_LABEL", creator=cls.owner
        )
        cls.annotation = Annotation.objects.create(
            raw_text="indemnify",
            json={"x": 1},
            page=1,
            annotation_label=label,
            creator=cls.owner,
            document=cls.document,
            corpus=cls.matter,
        )
        cls.thread = Conversation.objects.create(
            title="Strategy",
            creator=cls.owner,
            conversation_type=ConversationTypeChoices.THREAD,
            chat_with_corpus=cls.matter,
        )
        for user in (cls.colleague, cls.conflicted):
            for row in (
                cls.matter,
                cls.other_matter,
                cls.document,
                cls.other_document,
            ):
                set_permissions_for_obj_to_user(user, row, [P.CRUD], is_new=True)

    # -- helpers -------------------------------------------------------------
    def sees(self, user, row) -> bool:
        return type(row).objects.visible_to_user(user).filter(pk=row.pk).exists()

    def assert_reach(self, user, row, expected: bool, permission=P.READ):
        """The queryset filter and the single-object check must agree."""
        if permission == P.READ:
            self.assertEqual(self.sees(user, row), expected, f"filter: {user} {row}")
        self.assertEqual(
            row.user_can(user, permission), expected, f"check: {user} {row}"
        )


@enforced
class ScreenTests(EthicalWallCase):
    def setUp(self):
        self.wall = barriers.screen(
            "Lateral hire - Acme v. Beta",
            parties=[self.conflicted],
            objects=[self.matter],
            reference="CONF-2291",
        )

    def test_the_matter_and_everything_in_it_disappears_for_the_screened_user(self):
        for row in (self.matter, self.document, self.annotation, self.thread):
            with self.subTest(row=type(row).__name__):
                self.assert_reach(self.conflicted, row, False)
                self.assert_reach(self.colleague, row, True)
                self.assert_reach(self.owner, row, True)

    def test_other_matters_are_untouched(self):
        for row in (self.other_matter, self.other_document):
            self.assert_reach(self.conflicted, row, True)

    def test_write_permissions_are_taken_away_too(self):
        for permission in (P.UPDATE, P.DELETE, P.CRUD):
            self.assert_reach(self.conflicted, self.matter, False, permission)
            self.assert_reach(self.conflicted, self.document, False, permission)
            self.assert_reach(self.colleague, self.matter, True, permission)

    def test_a_full_grant_does_not_survive_the_wall(self):
        """Every permission at once (``P.ALL``) is checked against the wall too."""
        for row in (self.matter, self.other_matter):
            set_permissions_for_obj_to_user(self.conflicted, row, [P.ALL])
        self.assertFalse(self.matter.user_can(self.conflicted, P.ALL))
        self.assertTrue(self.other_matter.user_can(self.conflicted, P.ALL))

    def test_documents_filed_later_are_covered_by_the_cascade(self):
        late = Document.objects.create(title="Late filing", creator=self.owner)
        filed, _, _ = self.matter.add_document(document=late, user=self.owner)
        set_permissions_for_obj_to_user(self.conflicted, filed, [P.CRUD], is_new=True)
        self.assert_reach(self.conflicted, filed, False)
        self.assertEqual(self.wall.protected_objects.count(), 1)

    def test_corpus_document_services_respect_the_wall(self):
        for fetch in (
            CorpusDocumentService.get_corpus_documents,
            CorpusDocumentService.get_corpus_documents_visible_to_user,
        ):
            with self.subTest(fetch=fetch.__name__):
                self.assertFalse(fetch(self.conflicted, self.matter).exists())
                self.assertEqual(
                    list(fetch(self.colleague, self.matter)), [self.document]
                )

    def test_mention_search_does_not_reveal_walled_matters(self):
        self.assertNotIn(self.matter, mentionable_corpuses(self.conflicted))
        self.assertNotIn(self.document, mentionable_documents(self.conflicted))
        self.assertIn(self.matter, mentionable_corpuses(self.colleague))
        self.assertIn(self.document, mentionable_documents(self.colleague))
        self.assertIn(self.other_matter, mentionable_corpuses(self.conflicted))

    def test_search_cannot_retrieve_from_a_walled_matter(self):
        """Retrieval scope (what a search may hand back as text) honours walls."""
        for scope in (
            {},
            {"corpus_id": self.matter.pk},
            {"document_id": self.document.pk},
        ):
            with self.subTest(scope=scope):
                self.assertFalse(
                    BaseService.filter_retrievable(Annotation, self.conflicted, **scope)
                    .filter(pk=self.annotation.pk)
                    .exists()
                )
        # The author of the annotation is not screened and can still find it.
        self.assertTrue(
            BaseService.filter_retrievable(
                Annotation, self.owner, corpus_id=self.matter.pk
            )
            .filter(pk=self.annotation.pk)
            .exists()
        )

    def test_discussion_search_finds_nothing_said_on_a_walled_matter(self):
        """Message search hands back what the discussion views list, walls included."""
        embedder = get_default_embedder_path()
        vector = [0.5] * 384
        said = {
            self.owner: "the owner on strategy",
            self.conflicted: "the conflicted lawyer on strategy",
        }
        for author, text in said.items():
            ChatMessage.objects.create(
                conversation=self.thread,
                creator=author,
                msg_type="HUMAN",
                content=text,
            ).add_embedding(
                embedder, vector, configuration=embedding_fixtures.fingerprint(embedder)
            )

        def found(user):
            store = CoreChatMessageVectorStore(
                user_id=user.pk, corpus_id=self.matter.pk, embedder_path=embedder
            )
            hits = store.search(VectorSearchQuery(query_embedding=vector))
            return {hit.message.content for hit in hits}

        # Not even the message the screened lawyer wrote before the wall went up.
        self.assertEqual(found(self.conflicted), set())
        self.assertEqual(found(self.colleague), set(said.values()))

        self.wall.remove_parties(self.conflicted)
        self.assertEqual(found(self.conflicted), set(said.values()))

    def test_graphql_lists_omit_walled_matters(self):
        from config.graphql.schema import schema

        def titles(user):
            request = RequestFactory().post("/graphql/")
            request.user = user
            result = schema.execute_sync(
                "query { corpuses { edges { node { title } } } }",
                context_value=request,
            )
            self.assertIsNone(result.errors)
            assert result.data is not None
            return {edge["node"]["title"] for edge in result.data["corpuses"]["edges"]}

        self.assertNotIn("Acme v. Beta", titles(self.conflicted))
        self.assertIn("Unrelated", titles(self.conflicted))
        self.assertIn("Acme v. Beta", titles(self.colleague))

    def test_the_screened_users_own_work_on_the_matter_is_hidden_too(self):
        """Authorship alone does not reach back over the wall."""
        note = Note.objects.create(
            title="My note",
            content="privileged",
            creator=self.conflicted,
            document=self.document,
            corpus=self.matter,
        )
        own_thread = Conversation.objects.create(
            title="My thread",
            creator=self.conflicted,
            conversation_type=ConversationTypeChoices.THREAD,
            chat_with_corpus=self.matter,
        )
        own_chat = Conversation.objects.create(
            title="My chat",
            creator=self.conflicted,
            conversation_type=ConversationTypeChoices.CHAT,
            chat_with_document=self.document,
        )
        message = ChatMessage.objects.create(
            conversation=own_chat,
            creator=self.conflicted,
            msg_type="HUMAN",
            content="what does clause 4 say?",
        )
        elsewhere = Note.objects.create(
            title="Other note",
            content="fine",
            creator=self.conflicted,
            document=self.other_document,
            corpus=self.other_matter,
        )
        for row in (note, own_thread, own_chat, message):
            with self.subTest(row=type(row).__name__):
                self.assert_reach(self.conflicted, row, False)
        self.assert_reach(self.conflicted, elsewhere, True)
        self.assertFalse(note.user_can(self.conflicted, P.UPDATE))
        self.assertTrue(elsewhere.user_can(self.conflicted, P.UPDATE))

        self.wall.remove_parties(self.conflicted)
        for row in (note, own_thread, own_chat, message):
            with self.subTest(lifted=type(row).__name__):
                self.assert_reach(self.conflicted, row, True)

    def test_lifting_the_wall_restores_access(self):
        self.wall.remove_parties(self.conflicted)
        for row in (self.matter, self.document, self.annotation):
            self.assert_reach(self.conflicted, row, True)

    def test_the_wall_is_audited(self):
        self.assertEqual(
            list(
                AuditEvent.objects.filter(wall=self.wall)
                .order_by("id")
                .values_list("action", flat=True)
            ),
            ["wall_created", "party_added", "object_protected"],
        )


@enforced
class DocumentWallTests(EthicalWallCase):
    """A wall around one document, inside a corpus the user can still read.

    OpenContracts lets READ on a corpus stand in for READ on the documents
    filed in it. A wall around a single document must still hold on every one
    of those paths.
    """

    def setUp(self):
        sibling = Document.objects.create(title="Engagement letter", creator=self.owner)
        self.sibling, _, _ = self.matter.add_document(document=sibling, user=self.owner)
        for user in (self.colleague, self.conflicted):
            set_permissions_for_obj_to_user(user, self.sibling, [P.CRUD], is_new=True)
        label = AnnotationLabel.objects.create(
            text="term", label_type="TOKEN_LABEL", creator=self.owner
        )
        self.sibling_annotation = Annotation.objects.create(
            raw_text="fees",
            json={"x": 1},
            page=1,
            annotation_label=label,
            creator=self.owner,
            document=self.sibling,
            corpus=self.matter,
        )
        self.link = DocumentRelationship.objects.create(
            source_document=self.document,
            target_document=self.sibling,
            relationship_type="RELATIONSHIP",
            annotation_label=AnnotationLabel.objects.create(
                text="Amends", creator=self.owner, label_type="RELATIONSHIP_LABEL"
            ),
            corpus=self.matter,
            creator=self.owner,
        )
        self.wall = barriers.screen(
            "Privileged memo", parties=[self.conflicted], objects=[self.document]
        )

    def test_the_document_and_what_hangs_off_it_are_hidden(self):
        for row in (self.document, self.annotation):
            with self.subTest(row=type(row).__name__):
                self.assert_reach(self.conflicted, row, False)
                self.assert_reach(self.colleague, row, True)

    def test_the_annotation_rule_refuses_the_document_on_its_own(self):
        """``document_rows`` holds without a service's permission gate before it."""

        def listed(user, document, annotation):
            rows = document_rows(Annotation, document, self.matter.pk, user)
            return rows.filter(pk=annotation.pk).exists()

        self.assertFalse(listed(self.conflicted, self.document, self.annotation))
        self.assertTrue(listed(self.colleague, self.document, self.annotation))
        self.assertTrue(listed(self.conflicted, self.sibling, self.sibling_annotation))

    def test_the_rest_of_the_corpus_stays_reachable(self):
        for row in (self.matter, self.sibling, self.sibling_annotation, self.thread):
            with self.subTest(row=type(row).__name__):
                self.assert_reach(self.conflicted, row, True)

    def test_corpus_listings_leave_the_document_out(self):
        for fetch in (
            CorpusDocumentService.get_corpus_documents,
            CorpusDocumentService.get_corpus_documents_visible_to_user,
        ):
            with self.subTest(fetch=fetch.__name__):
                self.assertEqual(
                    list(fetch(self.conflicted, self.matter)), [self.sibling]
                )
                self.assertEqual(
                    set(fetch(self.colleague, self.matter)),
                    {self.document, self.sibling},
                )
        paths = readable_paths(self.conflicted, self.matter.pk)
        self.assertEqual(
            list(paths.values_list("document_id", flat=True)), [self.sibling.pk]
        )

    def test_search_leaves_the_document_out(self):
        for scope in (
            {},
            {"corpus_id": self.matter.pk},
            {"document_id": self.document.pk},
        ):
            with self.subTest(scope=scope):
                found = BaseService.filter_retrievable(
                    Annotation, self.conflicted, **scope
                )
                self.assertFalse(found.filter(pk=self.annotation.pk).exists())
        in_corpus = BaseService.filter_retrievable(
            Annotation, self.conflicted, corpus_id=self.matter.pk
        )
        self.assertTrue(in_corpus.filter(pk=self.sibling_annotation.pk).exists())

    def test_notes_and_document_relationships_follow(self):
        note = Note.objects.create(
            title="On the memo",
            content="privileged",
            creator=self.owner,
            document=self.document,
            corpus=self.matter,
        )
        own_note = Note.objects.create(
            title="Mine",
            content="privileged",
            creator=self.conflicted,
            document=self.document,
            corpus=self.matter,
        )
        for row in (note, own_note):
            self.assert_reach(self.conflicted, row, False)
        self.assert_reach(self.colleague, note, True)

        def links(user):
            return DocumentRelationshipService.get_visible_relationships(user=user)

        self.assertNotIn(self.link, links(self.conflicted))
        self.assertIn(self.link, links(self.colleague))

    def test_lifting_the_wall_restores_everything(self):
        self.wall.delete()
        for row in (self.document, self.annotation):
            self.assert_reach(self.conflicted, row, True)
        self.assertEqual(
            set(
                CorpusDocumentService.get_corpus_documents(self.conflicted, self.matter)
            ),
            {self.document, self.sibling},
        )


@enforced
class WallPrecedenceTests(EthicalWallCase):
    def test_a_screen_overrides_authorship(self):
        barriers.screen("Owner conflict", parties=[self.owner], objects=[self.matter])
        for row in (self.matter, self.document, self.annotation):
            self.assert_reach(self.owner, row, False)
        self.assert_reach(self.owner, self.other_matter, True)

    def test_a_screen_overrides_the_public_flag_for_its_parties_only(self):
        Corpus.objects.filter(pk=self.matter.pk).update(is_public=True)
        self.matter.refresh_from_db()
        barriers.screen("Public", parties=[self.conflicted], objects=[self.matter])
        self.assert_reach(self.conflicted, self.matter, False)
        self.assert_reach(self.stranger, self.matter, True)
        self.assert_reach(AnonymousUser(), self.matter, True)

    def test_a_negative_group_screens_members_as_they_join(self):
        conflicts = Group.objects.create(name="wall-conflicts")
        barriers.screen("Group screen", parties=[conflicts], objects=[self.matter])
        self.assert_reach(self.colleague, self.matter, True)
        self.colleague.groups.add(conflicts)
        self.assert_reach(self.colleague, self.matter, False)
        self.assert_reach(self.colleague, self.document, False)

    def test_a_restricted_wall_admits_only_its_parties(self):
        Corpus.objects.filter(pk=self.matter.pk).update(is_public=True)
        self.matter.refresh_from_db()
        team = Group.objects.create(name="wall-deal-team")
        self.colleague.groups.add(team)
        barriers.restrict("Deal team only", parties=[team], objects=[self.matter])

        self.assert_reach(self.colleague, self.matter, True)
        self.assert_reach(self.colleague, self.document, True)
        for outsider in (
            self.conflicted,
            self.owner,
            self.stranger,
            AnonymousUser(),
        ):
            with self.subTest(outsider=str(outsider)):
                self.assert_reach(outsider, self.matter, False)
                self.assert_reach(outsider, self.document, False)

    def test_being_listed_on_a_restricted_wall_grants_nothing(self):
        barriers.restrict("Listed", parties=[self.stranger], objects=[self.matter])
        self.assert_reach(self.stranger, self.matter, False)

    def test_a_legal_hold_freezes_writes_and_keeps_reads(self):
        barriers.hold(
            "Litigation hold",
            objects=[self.matter],
            permissions=[
                "corpuses.update_corpus",
                "corpuses.remove_corpus",
                "documents.update_document",
                "documents.remove_document",
            ],
        )
        for user in (self.owner, self.colleague):
            with self.subTest(user=user.username):
                self.assert_reach(user, self.matter, True)
                self.assert_reach(user, self.document, True)
                for permission in (P.UPDATE, P.DELETE, P.CRUD):
                    self.assert_reach(user, self.matter, False, permission)
                    self.assert_reach(user, self.document, False, permission)
                self.assert_reach(user, self.other_matter, True, P.UPDATE)
        # The queryset rule for writes agrees with the single-object check.
        editable = Corpus.objects.filter(authorized(Corpus, self.owner, P.UPDATE))
        self.assertNotIn(self.matter, editable)
        self.assertIn(self.other_matter, editable)

    def test_walls_bind_superusers_unless_exempted(self):
        admin = User.objects.create_superuser(username="wall-admin", password="pw")
        set_permissions_for_obj_to_user(admin, self.matter, [P.CRUD], is_new=True)
        self.assert_reach(admin, self.matter, True)
        barriers.screen("Admin conflict", parties=[admin], objects=[self.matter])
        self.assert_reach(admin, self.matter, False)
        with override_settings(WALLS_SUPERUSER_BYPASSES_WALLS=True):
            self.assert_reach(admin, self.matter, True)

    def test_an_expired_or_inactive_wall_no_longer_applies(self):
        wall = barriers.screen("Temp", parties=[self.conflicted], objects=[self.matter])
        self.assert_reach(self.conflicted, self.matter, False)
        Wall.objects.filter(pk=wall.pk).update(is_active=False)
        self.assert_reach(self.conflicted, self.matter, True)


class EnforcementSwitchTests(EthicalWallCase):
    """Walls are dormant unless ``WALLS_ENFORCE_WALLS`` is on."""

    def setUp(self):
        barriers.screen("Dormant", parties=[self.conflicted], objects=[self.matter])

    def queries(self, action) -> int:
        with CaptureQueriesContext(connection) as captured:
            action()
        return len(captured)

    def test_walls_are_ignored_while_enforcement_is_off(self):
        for row in (self.matter, self.document, self.annotation, self.thread):
            self.assert_reach(self.conflicted, row, True)
        self.assertEqual(ethical_walls.fence(Corpus, self.conflicted), Q())
        self.assertEqual(
            ethical_walls.scope_fence(self.conflicted, corpus="corpus"), Q()
        )
        self.assertFalse(ethical_walls.walled(self.conflicted, self.matter, P.READ))

    def test_no_query_is_added_while_enforcement_is_off(self):
        fresh = Corpus.objects.get(pk=self.matter.pk)
        with self.assertNumQueries(0):
            # Authorship alone decides; no wall lookup is made.
            self.assertTrue(fresh.user_can(self.owner, P.READ))
        sql = str(Corpus.objects.visible_to_user(self.conflicted).query)
        self.assertNotIn("walls_", sql)
        with enforced:
            self.assertNotEqual(
                sql, str(Corpus.objects.visible_to_user(self.conflicted).query)
            )

    def test_enforcement_costs_one_query_per_object_check(self):
        fresh = Corpus.objects.get(pk=self.matter.pk)
        with enforced:
            self.assertEqual(
                self.queries(lambda: fresh.user_can(self.owner, P.READ)), 1
            )
            self.assertFalse(
                Corpus.objects.get(pk=self.matter.pk).user_can(self.conflicted, P.READ)
            )

    def test_enforcement_does_not_walk_the_corpus_tree(self):
        """Otherwise every check would cost more with each corpus in the install."""
        barriers.screen("S", parties=[self.conflicted], objects=[self.matter])
        note = Note.objects.create(
            title="n", creator=self.owner, document=self.document, corpus=self.matter
        )
        with enforced, CaptureQueriesContext(connection) as queries:
            for user in (self.owner, self.conflicted):
                for row in (self.document, self.annotation, note, self.thread):
                    self.sees(user, row)
                    row.user_can(user, P.READ)
                self.matter.user_can(user, P.READ)
        lookups = [q["sql"] for q in queries if "walls_wall" in q["sql"]]
        self.assertTrue(lookups)
        self.assertNotIn("RECURSIVE", " ".join(lookups))

    def test_a_request_remembers_wall_checks(self):
        request = RequestFactory().get("/")
        with enforced:
            self.assertEqual(
                self.queries(
                    lambda: ethical_walls.walled(
                        self.conflicted, self.matter, P.READ, request=request
                    )
                ),
                2,  # Which walls concern this person, and is the matter behind one?
            )
            with self.assertNumQueries(0):
                self.assertTrue(
                    ethical_walls.walled(
                        self.conflicted, self.matter, P.READ, request=request
                    )
                )
            # An object that cannot carry attributes simply is not cached on.
            self.assertTrue(
                ethical_walls.walled(
                    self.conflicted, self.matter, P.READ, request=object()
                )
            )

    def test_nothing_changes_for_people_whom_no_wall_concerns(self):
        """One short lookup, and the queries are those of an install without walls."""
        team = Group.objects.create(name="deal team")
        self.owner.groups.add(team)
        ended = timezone.now() - timedelta(days=1)
        both = [self.matter, self.document]
        barriers.restrict("Deal", parties=[team], objects=both)
        barriers.screen("Over", parties=[self.owner], objects=both, expires_at=ended)
        barriers.hold("Hold", objects=both, permissions=["corpuses.update_corpus"])
        models: list[Any] = [Corpus, Document, Annotation, Relationship, Note]
        models += [Conversation, ChatMessage, Extract, Analysis, Datacell]

        def queries(user) -> dict[str, str]:
            found = {}
            for model in models:
                with suppress(EmptyResultSet):  # Nothing of the kind is public.
                    rows = model.objects.visible_to_user(user)
                    found[model.__name__] = str(rows.query)
            return found

        outside = (self.colleague, AnonymousUser())
        plain = queries(self.owner)
        unhindered = [queries(user) for user in outside]
        with enforced:
            self.assertEqual(queries(self.owner), plain)
            # The hold concerns everyone, but only for what it names.
            self.assertFalse(self.matter.user_can(self.owner, P.UPDATE))
            self.assertTrue(self.matter.user_can(self.owner, P.READ))
            self.assertTrue(self.document.user_can(self.owner, P.UPDATE))
            # Someone outside the team is stopped, and so is a visitor.
            for user, before in zip(outside, unhindered):
                now = queries(user)
                for name in ("Corpus", "Document", "Annotation", "Note"):
                    self.assertNotEqual(now[name], before[name], name)

    def test_what_can_be_mentioned_is_looked_up_without_walls_too(self):
        def queries(user) -> list[str]:
            with answering(RequestFactory().get("/")):
                lists = (mentionable_corpuses(user), mentionable_documents(user))
                return [str(rows.query) for rows in lists]

        plain = queries(self.colleague)
        self.assertNotIn("walls_", "".join(plain))
        with enforced:
            self.assertEqual(queries(self.colleague), plain)
            hold = ["corpuses.update_corpus", "documents.update_document"]
            barriers.hold("Hold", objects=[self.matter], permissions=hold)
            for sql, before in zip(queries(self.colleague), plain):
                self.assertNotEqual(sql, before)

    def test_a_wall_is_noticed_at_once_outside_a_request(self):
        """A socket or a task keeps the same account for a long time."""
        with enforced:
            self.assertTrue(self.matter.user_can(self.colleague, P.READ))
            wall = barriers.screen(
                "New", parties=[self.colleague], objects=[self.matter]
            )
            self.assert_reach(self.colleague, self.matter, False)
            wall.remove_parties(self.colleague)
            self.assert_reach(self.colleague, self.matter, True)

    def test_a_check_outside_a_request_asks_once(self):
        """A socket or a task hands over no request."""

        def lookups(user, check) -> int:
            with enforced, CaptureQueriesContext(connection) as captured:
                check(user)
            return sum('FROM "walls_wall"' in q["sql"][:200] for q in captured)

        barriers.screen("S", parties=[self.conflicted], objects=[self.other_matter])
        for user in (self.colleague, self.conflicted):
            for name, check in {
                "one row": lambda user: self.annotation.user_can(user, P.UPDATE),
                "a list": lambda user: list(Annotation.objects.visible_to_user(user)),
                "a search": lambda user: list(
                    BaseService.filter_retrievable(Annotation, user)
                ),
            }.items():
                with self.subTest(name, user=user.username):
                    self.assertEqual(lookups(user, check), 1)

    def test_an_event_loop_builds_the_condition_without_asking(self):
        """No query may run there. The one that is built asks when it runs."""

        async def titles(user):
            rows = Corpus.objects.visible_to_user(user)
            self.assertIn("walls_", str(rows.query))
            return {corpus.title async for corpus in rows}

        barriers.screen("S", parties=[self.conflicted], objects=[self.matter])
        with enforced:
            self.assertIn(self.matter.title, async_to_sync(titles)(self.colleague))
            seen = async_to_sync(titles)(self.conflicted)
        self.assertNotIn(self.matter.title, seen)
        self.assertIn(self.other_matter.title, seen)

    def test_agent_tools_read_notes_behind_no_wall(self):
        """They build their query inside the event loop of the agent."""
        for corpus, document in (
            (self.matter, self.document),
            (self.other_matter, self.other_document),
        ):
            Note.objects.create(
                title="Rent", creator=self.owner, corpus=corpus, document=document
            )
        barriers.screen("S", parties=[self.conflicted], objects=[self.matter])
        for user, document, found in (
            (self.colleague, self.document, 1),
            (self.conflicted, self.document, 0),
            (self.conflicted, self.other_document, 1),
        ):
            with enforced, self.subTest(user=user.username, document=document.title):
                listed = async_to_sync(aget_notes_for_document_corpus)(
                    document.pk, user_id=user.pk
                )
                searched = async_to_sync(asearch_document_notes)(
                    document.pk, "Rent", user_id=user.pk
                )
                self.assertEqual((len(listed), len(searched)), (found, found))

    def test_an_eager_task_notices_a_wall_the_request_does_not_know(self):
        """The task runs inside the request where Celery has no worker."""
        matter = self.other_matter

        @shared_task(name="tests.reads_the_matter")
        def reads(user_id) -> bool:
            return matter.user_can(User.objects.get(pk=user_id), P.READ)

        with enforced, answering(RequestFactory().get("/")):
            before = current_scope()
            self.assertTrue(matter.user_can(self.conflicted, P.READ))
            barriers.screen("S", parties=[self.conflicted], objects=[matter])
            self.assertFalse(reads.apply(args=[self.conflicted.pk]).get())
            self.assertIs(current_scope(), before)

    def test_a_visitor_and_nobody_are_two_people(self):
        """A screen can name visitors, by the account that stands for them."""
        visitor = User.objects.get(username=settings.ANONYMOUS_USER_NAME)
        Corpus.objects.filter(pk=self.matter.pk).update(is_public=True)
        matter = Corpus.objects.get(pk=self.matter.pk)
        barriers.screen("S", parties=[visitor], objects=[matter])
        for order in ((None, AnonymousUser()), (AnonymousUser(), None)):
            request = RequestFactory().get("/")
            with enforced:
                answers = {
                    user: ethical_walls.walled(user, matter, P.READ, request=request)
                    for user in order
                }
            self.assertEqual(answers, {None: False, order[order[0] is None]: True})

    def test_a_request_looks_up_the_walls_of_a_person_once(self):
        self.client.force_login(self.conflicted)
        query = "{ corpuses { edges { node { title } } } documents { totalCount } }"

        def titles() -> list[str]:
            answer = self.client.post(
                "/graphql/", {"query": query}, content_type="application/json"
            ).json()
            self.assertNotIn("errors", answer)
            return [e["node"]["title"] for e in answer["data"]["corpuses"]["edges"]]

        with enforced:
            titles()  # The first request of a process also fills other caches.
            with CaptureQueriesContext(connection) as captured:
                self.assertNotIn(self.matter.title, titles())
            lookups = [q for q in captured if 'FROM "walls_wall"' in q["sql"][:200]]
            self.assertEqual(len(lookups), 1)
            self.assertIsNone(current_scope())
            # Nothing is left of it in the next one.
            Wall.objects.update(is_active=False)
            self.assertIn(self.matter.title, titles())

    def test_the_request_is_known_under_asgi(self):
        """There the middleware and the view can run in different threads."""
        seen = []

        def look(view, request, *args, **kwargs):
            seen.append(current_scope() is request)
            return dispatch(view, request, *args, **kwargs)

        dispatch = GraphQLView.dispatch
        with patch.object(GraphQLView, "dispatch", look):
            async_to_sync(self.async_client.post)(
                "/graphql/", {"query": "{ me { id } }"}, content_type="application/json"
            )
        self.assertEqual(seen, [True])

    def test_unsaved_rows_are_never_walled(self):
        with enforced:
            self.assertFalse(
                ethical_walls.walled(self.conflicted, Corpus(title="new"), P.READ)
            )

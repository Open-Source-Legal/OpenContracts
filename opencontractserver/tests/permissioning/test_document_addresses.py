"""Slugs are unique per creator, so a mention means the document at its whole address."""

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from walls import barriers

from opencontractserver.annotations.models import Annotation
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.documents.services import DocumentAddressService
from opencontractserver.tests.helpers import execute_as
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

POST = """
    mutation ($conversation: String!, $text: String!) {
        createThreadMessage(conversationId: $conversation, content: $text) {
            ok obj { sourceDocument { title } }
        }
    }
"""
RESOURCES = """
    query ($id: ID!) { chatMessage(id: $id) { mentionedResources { type title url link } } }
"""


class SharedSlugTests(TestCase):
    """``alice`` and ``bob`` each have a corpus ``deals`` with a document ``lease``."""

    def setUp(self):
        self.alice, self.bob, self.reader = (
            User.objects.create_user(username=name, slug=name)
            for name in ("alice", "bob", "reader")
        )
        self.corpuses, self.documents, self.loose = {}, {}, {}
        for user in (self.alice, self.bob):
            corpus = Corpus.objects.create(
                title=f"{user.slug}'s deals", slug="deals", creator=user, is_public=True
            )
            self.corpuses[user] = corpus
            self.documents[user] = self.add(corpus, user, f"{user.slug}'s lease")
            self.loose[user] = Document.objects.create(
                title=f"{user.slug}'s memo", slug="memo", creator=user, is_public=True
            )
        self.thread = Conversation.objects.create(
            title="Rent",
            chat_with_corpus=self.corpuses[self.alice],
            conversation_type=ConversationTypeChoices.THREAD,
            creator=self.alice,
        )

    def add(self, corpus, user, title, slug="lease"):
        document, _, _ = corpus.add_document(
            document=Document.objects.create(title=title, creator=user), user=user
        )
        Document.objects.filter(pk=document.pk).update(slug=slug)
        document.refresh_from_db()
        return document

    def linked_by(self, user, *addresses):
        """Post a message that links to ``addresses``, and see what was stored."""
        text = " ".join(f"[a document]({address})" for address in addresses)
        result = execute_as(
            user,
            POST,
            conversation=to_global_id("ConversationType", self.thread.pk),
            text=text,
        )["createThreadMessage"]
        self.assertTrue(result["ok"])
        self.message = ChatMessage.objects.latest("pk")
        return self.message.source_document

    def shown_to(self, user):
        """The mentions in the last message, as ``user`` gets them."""
        message = to_global_id("MessageType", self.message.pk)
        resources = execute_as(user, RESOURCES, id=message)["chatMessage"]
        resources = resources["mentionedResources"]
        self.links = {m["link"]: (m["title"], m["url"]) for m in resources}
        return [(m["title"], m["url"]) for m in resources]

    def test_a_message_links_to_the_document_of_the_owner_it_names(self):
        for owner in (self.alice, self.bob):
            in_corpus = f"/d/{owner.slug}/deals/lease"
            named = f"{in_corpus}?creator={owner.slug}"
            for address, document, url in (
                (f"/d/{owner.slug}/memo", self.loose[owner], f"/d/{owner.slug}/memo"),
                (in_corpus, self.documents[owner], named),
                (named, self.documents[owner], named),
            ):
                with self.subTest(address):
                    self.assertEqual(self.linked_by(self.alice, address), document)
                    self.assertEqual(
                        self.shown_to(self.reader), [(document.title, url)]
                    )

    def test_a_corpus_mention_means_the_owner_it_names(self):
        for owner in (self.alice, self.bob):
            address = f"/c/{owner.slug}/deals"
            with self.subTest(address):
                self.assertIsNone(self.linked_by(self.alice, address))
                self.assertEqual(
                    self.shown_to(self.reader), [(f"{owner.slug}'s deals", address)]
                )

    def test_another_member_can_have_added_the_document(self):
        document = self.add(
            self.corpuses[self.alice], self.bob, "bob's note", slug="note"
        )
        self.assertEqual(self.linked_by(self.alice, "/d/alice/deals/note"), document)
        for address in ("/d/bob/deals/note", "/d/alice/note"):
            with self.subTest(address):
                self.assertIsNone(self.linked_by(self.alice, address))
                self.assertEqual(self.shown_to(self.alice), [])

    def test_the_first_document_in_the_text_is_linked(self):
        addresses = [f"/d/{owner.slug}/memo" for owner in (self.bob, self.alice)]
        self.assertEqual(self.linked_by(self.alice, *addresses), self.loose[self.bob])
        self.assertEqual(
            self.linked_by(self.alice, *reversed(addresses)), self.loose[self.alice]
        )

    def test_each_link_leads_to_its_own_document(self):
        """The server names the corpus and the creator, which a link can leave out."""
        annotation = Annotation.objects.create(
            document=self.documents[self.bob],
            corpus=self.corpuses[self.bob],
            raw_text="Rent",
            creator=self.bob,
        )
        annotated = f"/d/bob/lease?ann={annotation.pk}"
        self.linked_by(self.alice, "/d/alice/lease", "/d/bob/lease", annotated)
        self.shown_to(self.reader)
        self.assertEqual(
            self.links,
            {
                "/d/alice/lease": (
                    "alice's lease",
                    "/d/alice/deals/lease?creator=alice",
                ),
                "/d/bob/lease": ("bob's lease", "/d/bob/deals/lease?creator=bob"),
                annotated: ("Annotation", annotated),
            },
        )
        # What the reader cannot open is left out, not replaced by the other one.
        barriers.screen("Conflict", [self.reader], [self.documents[self.alice]])
        with override_settings(WALLS_ENFORCE_WALLS=True):
            self.shown_to(self.reader)
        self.assertEqual(set(self.links), {"/d/bob/lease", annotated})

    def test_a_document_without_an_address_keeps_the_one_in_the_message(self):
        """Its creator has no slug, as in accounts from before there were slugs."""
        annotation = Annotation.objects.create(
            document=self.loose[self.bob], raw_text="Rent", creator=self.bob
        )
        links = ["@document:memo", f"[Rent](/d/bob/memo?ann={annotation.pk})"]
        Document.objects.filter(pk=self.loose[self.alice].pk).delete()
        User.objects.filter(pk=self.bob.pk).update(slug="")
        self.message = ChatMessage.objects.create(
            conversation=self.thread, creator=self.alice, content=" ".join(links)
        )
        message = to_global_id("MessageType", self.message.pk)
        query = """query ($id: ID!) { chatMessage(id: $id) {
            mentionedResources { url document { url } } } }"""
        resources = execute_as(self.alice, query, id=message)["chatMessage"]
        annotated = f"/d/bob/memo?ann={annotation.pk}"
        self.assertCountEqual(
            resources["mentionedResources"],
            [
                {"url": annotated, "document": {"url": annotated}},
                {"url": "/d/_/memo", "document": None},
            ],
        )

    def test_more_links_take_no_more_queries(self):
        addresses = []
        for number in range(4):
            corpus = Corpus.objects.create(
                title="Deal", slug=f"deal-{number}", creator=self.bob, is_public=True
            )
            self.add(corpus, self.bob, "Side letter", slug=f"letter-{number}")
            addresses += [
                f"/d/bob/deal-{number}/letter-{number}",
                f"/d/bob/letter-{number}",
            ]

        def count(links):
            self.linked_by(self.alice, *links)
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(len(self.shown_to(self.reader)), len(links))
            return len(queries)

        self.assertEqual(count(addresses), count(addresses[:2]))

    def test_a_link_names_the_document_that_it_opens(self):
        """Two documents in one corpus share a slug. An address that does not say whose
        it means opens the older one. Links from the server say it."""
        corpus = self.corpuses[self.alice]
        older, newer = (
            self.add(corpus, user, f"{user.slug}'s plan", slug="plan")
            for user in (self.alice, self.bob)
        )
        Document.objects.filter(pk__in=[older.pk, newer.pk]).update(is_public=True)
        in_corpus = "/d/alice/deals/plan"
        alices, bobs = (f"{in_corpus}?creator={name}" for name in ("alice", "bob"))

        def check(*expected):
            self.linked_by(self.alice, in_corpus, "/d/alice/plan", "/d/bob/plan")
            self.shown_to(self.reader)
            self.assertEqual(list(self.links.values()), list(expected))
            for title, url in expected:
                path, _, creator = url.partition("?creator=")
                *_, owner, slug = path.split("/")
                opened = DocumentAddressService.resolve(
                    self.reader,
                    "alice" if owner == "deals" else owner,
                    slug,
                    "deals" if owner == "deals" else None,
                    creator_slug=creator,
                )
                assert opened is not None
                self.assertEqual(opened.title, title)

        check(("alice's plan", alices), ("alice's plan", alices), ("bob's plan", bobs))
        corpus.remove_document(document=older, user=self.alice)
        Document.objects.filter(pk=older.pk).update(is_public=True)
        check(
            ("bob's plan", bobs),
            ("alice's plan", "/d/alice/plan"),
            ("bob's plan", bobs),
        )

    def test_a_document_is_named_to_those_who_read_it_through_the_corpus(self):
        document = self.documents[self.bob]
        Document.objects.filter(pk=document.pk).update(is_public=False)
        Corpus.objects.filter(pk=self.corpuses[self.bob].pk).update(is_public=False)
        set_permissions_for_obj_to_user(self.alice, self.corpuses[self.bob], [P.READ])
        address = "/d/bob/deals/lease"
        self.linked_by(self.bob, address, "/d/bob/lease")
        self.assertEqual(
            self.shown_to(self.alice), [("bob's lease", f"{address}?creator=bob")]
        )
        self.assertEqual(self.shown_to(self.reader), [])

    def test_what_the_author_may_not_read_is_not_linked(self):
        Corpus.objects.filter(pk=self.corpuses[self.bob].pk).update(is_public=False)
        for document in (self.documents[self.bob], self.loose[self.bob]):
            Document.objects.filter(pk=document.pk).update(is_public=False)
        for address, document in (
            ("/d/bob/memo", self.loose[self.bob]),
            ("/d/bob/deals/lease", self.documents[self.bob]),
        ):
            with self.subTest(address):
                self.assertIsNone(self.linked_by(self.alice, address))
        # READ on the corpus opens the document at its address in the corpus.
        set_permissions_for_obj_to_user(self.alice, self.corpuses[self.bob], [P.READ])
        self.assertEqual(
            self.linked_by(self.alice, "/d/bob/deals/lease"),
            self.documents[self.bob],
        )
        self.assertIsNone(self.linked_by(self.alice, "/d/bob/lease"))

    def test_a_versioned_slug_prefers_the_independently_readable_tree(self):
        corpus = self.corpuses[self.alice]
        older, newer = (
            self.add(corpus, user, f"{user.slug}'s draft", slug="draft")
            for user in (self.alice, self.bob)
        )
        Document.objects.filter(pk__in=[older.pk, newer.pk]).update(is_public=False)
        set_permissions_for_obj_to_user(self.reader, newer, [P.READ])
        newer.path_records.update(version_number=2)
        for older_version in (1, 2):
            older.path_records.update(version_number=older_version)
            with self.subTest(older_version=older_version):
                self.assertEqual(
                    DocumentAddressService.resolve(
                        self.reader, "alice", "draft", "deals", 2
                    ),
                    newer,
                )
                self.assertEqual(
                    DocumentAddressService.resolve(
                        self.reader, "alice", "draft", "deals"
                    ),
                    older,
                )

    def test_a_reader_of_the_corpus_opens_the_version_that_is_filed_now(self):
        """Links from citations name the version. An earlier one takes READ on it."""
        document = self.documents[self.bob]
        Document.objects.filter(pk=document.pk).update(is_public=False)
        Corpus.objects.filter(pk=self.corpuses[self.bob].pk).update(is_public=False)
        set_permissions_for_obj_to_user(self.alice, self.corpuses[self.bob], [P.READ])

        def opened(user, version):
            return DocumentAddressService.resolve(
                user, "bob", "lease", "deals", version
            )

        self.assertEqual(opened(self.alice, 1), document)
        self.assertIsNone(opened(self.alice, 2))
        self.assertIsNone(opened(self.reader, 1))
        document.path_records.update(is_current=False)
        self.assertIsNone(opened(self.alice, 1))
        set_permissions_for_obj_to_user(self.alice, document, [P.READ])
        self.assertEqual(opened(self.alice, 1), document)

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_wall_hides_the_document_at_every_address(self):
        document = self.documents[self.alice]
        barriers.screen("Conflict", [self.bob], [document])
        for user, expected in ((self.alice, document), (self.bob, None)):
            for corpus, version in ((None, None), ("deals", None), ("deals", 1)):
                with self.subTest(user=user.slug, corpus=corpus, version=version):
                    self.assertEqual(
                        DocumentAddressService.resolve(
                            user, "alice", "lease", corpus, version
                        ),
                        expected,
                    )

    def test_a_document_in_the_trash_has_no_address_in_the_corpus(self):
        document = self.documents[self.alice]
        self.corpuses[self.alice].remove_document(document=document, user=self.alice)
        self.assertIsNone(
            DocumentAddressService.resolve(self.alice, "alice", "lease", "deals")
        )

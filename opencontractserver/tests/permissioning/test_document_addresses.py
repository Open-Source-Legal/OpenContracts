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
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.documents.services import DocumentAddressService
from opencontractserver.tests.helpers import execute_as
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.mention_parser import parse_mentions_from_content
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
OPEN = """
    query ($slug: String = "plan", $version: Int, $by: String) {
        documentInCorpusBySlugs(
            userSlug: "alice", corpusSlug: "deals", documentSlug: $slug
            versionNumber: $version, documentCreatorSlug: $by
        ) { title }
    }
"""
VERSIONS = """
    query ($document: ID!, $corpus: ID!) {
        document(id: $document) {
            corpusVersions(corpusId: $corpus) {
                versionNumber documentSlug documentCreatorSlug isCurrent
            }
        }
    }
"""
MENTION = """
    query ($corpus: ID!) {
        searchDocumentsForMention(textSearch: "plan", corpusId: $corpus) {
            edges { node { title linkCorpus(corpusId: $corpus) { slug } } }
        }
    }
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
            for address, document in (
                (f"/d/{owner.slug}/memo", self.loose[owner]),
                (f"/d/{owner.slug}/deals/lease", self.documents[owner]),
            ):
                with self.subTest(address):
                    self.assertEqual(self.linked_by(self.alice, address), document)
                    self.assertEqual(
                        self.shown_to(self.reader), [(document.title, address)]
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
        """The server names the corpus, which a link without one leaves out."""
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
                "/d/alice/lease": ("alice's lease", "/d/alice/deals/lease"),
                "/d/bob/lease": ("bob's lease", "/d/bob/deals/lease"),
                annotated: ("Annotation", annotated),
            },
        )
        # What the reader cannot open is left out, not replaced by the other one.
        barriers.screen("Conflict", [self.reader], [self.documents[self.alice]])
        with override_settings(WALLS_ENFORCE_WALLS=True):
            self.shown_to(self.reader)
        self.assertEqual(set(self.links), {"/d/bob/lease", annotated})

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
        """Two documents in one corpus share a slug, so their links name the creator."""
        corpus = self.corpuses[self.alice]
        older, newer = (
            self.add(corpus, user, f"{user.slug}'s plan", slug="plan")
            for user in (self.alice, self.bob)
        )
        Document.objects.filter(pk__in=[older.pk, newer.pk]).update(is_public=True)
        in_corpus = "/d/alice/deals/plan"

        def check(*expected):
            self.linked_by(self.alice, in_corpus, "/d/alice/plan", "/d/bob/plan")
            self.shown_to(self.reader)
            self.assertEqual(list(self.links.values()), list(expected))
            for title, url in expected:
                [address] = parse_mentions_from_content(f"[x]({url})")["documents"]
                opened = DocumentAddressService.resolve(
                    self.reader, **address._asdict()
                )
                assert opened is not None
                self.assertEqual(opened.title, title)

        check(
            ("alice's plan", f"{in_corpus}?by=alice"),
            ("alice's plan", f"{in_corpus}?by=alice"),
            ("bob's plan", f"{in_corpus}?by=bob"),
        )
        corpus.remove_document(document=older, user=self.alice)
        Document.objects.filter(pk=older.pk).update(is_public=True)
        # The reader can still open the earlier place of the one in the trash.
        check(
            ("bob's plan", f"{in_corpus}?by=bob"),
            ("alice's plan", "/d/alice/plan"),
            ("bob's plan", f"{in_corpus}?by=bob"),
        )

    def share_a_slug(self):
        """``alice`` and ``bob`` each have a "plan" in the corpus of ``alice``."""
        corpus = self.corpuses[self.alice]
        plans = [
            self.add(corpus, user, f"{user.slug}'s plan", slug="plan")
            for user in (self.alice, self.bob)
        ]
        # They can be read through the corpus only.
        Document.objects.filter(pk__in=[p.pk for p in plans]).update(is_public=False)
        return plans

    def replace(self, document, **fields):
        """A new version by ``alice``, whoever made the first one, as older rows have."""
        version = Document.objects.create(
            creator=self.alice,
            version_tree_id=document.version_tree_id,
            is_current=False,
            **fields,
        )
        document.path_records.update(is_current=False)
        DocumentPath.objects.create(
            document=version,
            corpus=self.corpuses[self.alice],
            creator=self.alice,
            path=f"/{version.pk}",
            version_number=2,
            parent=document.path_records.get(),
        )
        return version

    def opened_by_query(self, user, **names):
        found = execute_as(user, OPEN, **names)["documentInCorpusBySlugs"]
        return found and found["title"]

    def test_the_route_opens_the_document_of_the_creator_it_names(self):
        self.share_a_slug()
        for user in (self.alice, self.bob, self.reader):
            for creator, title in (
                ("alice", "alice's plan"),
                ("bob", "bob's plan"),
                # Links from before name nobody, and open what they always did.
                (None, "alice's plan"),
                ("", "alice's plan"),
                ("reader", None),
                ("nobody", None),
            ):
                with self.subTest(user=user.slug, creator=creator):
                    self.assertEqual(self.opened_by_query(user, by=creator), title)

    def test_the_route_opens_an_earlier_version_of_the_document_it_names(self):
        older, newer = self.share_a_slug()
        for plan in (older, newer):
            set_permissions_for_obj_to_user(self.reader, plan, [P.READ])
        for creator, title in (("alice", "alice's plan"), ("bob", "bob's plan")):
            with self.subTest(creator=creator):
                self.assertEqual(
                    self.opened_by_query(self.reader, by=creator, version=1), title
                )
                self.assertIsNone(
                    self.opened_by_query(self.reader, by=creator, version=2)
                )

    def test_the_creator_is_that_of_the_version_with_the_slug(self):
        """New versions keep the creator of the first one, but older rows may not."""
        first = self.add(self.corpuses[self.alice], self.bob, "first", slug="draft")
        self.replace(first, title="second", slug="draft-2")
        set_permissions_for_obj_to_user(self.reader, first, [P.READ])
        for slug, creator, version, title in (
            ("draft-2", "alice", None, "second"),
            ("draft-2", "alice", 1, "first"),
            ("draft", "bob", 1, "first"),
            ("draft", "bob", 2, "second"),
            # Bob has no document with the slug of the second version, nor Alice one
            # with that of the first. The slug of an old version opens that one only.
            ("draft-2", "bob", None, None),
            ("draft-2", "bob", 1, None),
            ("draft", "alice", 1, None),
            ("draft", "bob", None, None),
        ):
            with self.subTest(slug=slug, creator=creator, version=version):
                self.assertEqual(
                    self.opened_by_query(
                        self.reader, by=creator, slug=slug, version=version
                    ),
                    title,
                )

    def test_each_version_tells_how_to_link_to_it(self):
        """As the app does, when somebody picks a version of a document."""
        corpus = self.corpuses[self.alice]
        first = self.add(corpus, self.bob, "first", slug="draft")
        second = self.replace(first, title="second", slug="draft-2")
        for document in (first, second):
            set_permissions_for_obj_to_user(self.reader, document, [P.READ])
        found = execute_as(
            self.reader,
            VERSIONS,
            document=to_global_id("DocumentType", second.pk),
            corpus=to_global_id("CorpusType", corpus.pk),
        )
        self.assertEqual(
            {
                version["versionNumber"]: self.opened_by_query(
                    self.reader,
                    slug=version["documentSlug"],
                    by=version["documentCreatorSlug"],
                    version=None if version["isCurrent"] else version["versionNumber"],
                )
                for version in found["document"]["corpusVersions"]
            },
            {1: "first", 2: "second"},
        )

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_naming_the_creator_does_not_reveal_a_document_behind_a_wall(self):
        older, newer = self.share_a_slug()
        barriers.screen("Conflict", [self.reader], [older])
        self.assertIsNone(self.opened_by_query(self.reader, by="alice"))
        self.assertEqual(self.opened_by_query(self.reader, by=None), newer.title)
        # A link made for this reader does not hint that somebody else has the slug.
        corpus = self.corpuses[self.alice]
        paths = {
            user: DocumentAddressService.paths_in(user, [(corpus, newer)])
            for user in (self.reader, self.bob)
        }
        self.assertEqual(
            {user.slug: list(found.values()) for user, found in paths.items()},
            {"reader": ["/d/alice/deals/plan"], "bob": ["/d/alice/deals/plan?by=bob"]},
        )

    def test_a_mention_keeps_to_its_document_when_it_asks_for_a_version(self):
        """Without a creator, a version is looked up by another rule than a document.

        The oldest document comes first, but a version of one that the reader has a
        grant on comes before it. So what a slug alone means depends on ``?v=``.
        """
        older, newer = self.share_a_slug()
        set_permissions_for_obj_to_user(self.reader, newer, [P.READ])
        self.assertEqual(self.opened_by_query(self.reader), older.title)
        self.assertEqual(self.opened_by_query(self.reader, version=1), newer.title)

        written = "/d/alice/deals/plan?by=alice&v=1"
        self.assertEqual(self.linked_by(self.alice, written), older)
        [(title, url)] = self.shown_to(self.reader)
        self.assertEqual(title, older.title)
        # The app adds the version to this address where a link names no corpus.
        [address] = parse_mentions_from_content(f"[x]({url}&v=1)")["documents"]
        self.assertEqual(
            DocumentAddressService.resolve(self.reader, **address._asdict()), older
        )

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_an_address_never_means_another_document(self):
        """``bob`` has a plan, and made the first version of one that is ``alice``'s."""
        corpus = self.corpuses[self.alice]
        bobs = self.add(corpus, self.bob, "bob's plan", slug="plan")
        first = self.add(corpus, self.bob, "first", slug="draft")
        second = self.replace(first, title="alice's plan", slug="plan")
        for document in (bobs, first, second):
            set_permissions_for_obj_to_user(self.reader, document, [P.READ])

        def opened(by="bob"):
            return [
                self.opened_by_query(self.reader, by=by, version=version)
                for version in (None, 1)
            ]

        self.assertEqual(opened(), [bobs.title] * 2)
        barriers.screen("Conflict", [self.reader], [bobs])
        # As if nobody had one, or as for a person who never was here.
        self.assertEqual(opened(), [None, None])
        self.assertEqual(opened(by="nobody"), [None, None])
        self.assertEqual(opened(by="alice"), [second.title, first.title])

    def test_a_message_keeps_the_version_that_its_link_opens(self):
        plan = self.add(self.corpuses[self.alice], self.bob, "first", slug="plan")
        second = self.replace(plan, title="second", slug="plan-2")
        set_permissions_for_obj_to_user(self.alice, plan, [P.READ])
        for link, document in (
            ("/d/alice/deals/plan-2?by=alice", second),
            ("/d/alice/deals/plan-2?by=alice&v=1", plan),
            ("/d/alice/deals/plan?by=bob&v=1", plan),
            ("/d/alice/deals/plan-2?by=alice&v=3", None),
            (f"/d/alice/deals/plan-2?by=alice&v={'9' * 5000}", None),
            # Opens the current version, like no number at all.
            ("/d/alice/deals/plan-2?by=alice&v=0", second),
            ("/d/alice/deals/plan-2?by=alice&v=x", second),
        ):
            with self.subTest(link=link):
                self.assertEqual(self.linked_by(self.alice, link), document)

    def test_a_message_links_to_the_document_of_the_creator_it_names(self):
        older, newer = self.share_a_slug()
        in_corpus = "/d/alice/deals/plan"
        for address, document, url in (
            (f"{in_corpus}?by=bob", newer, f"{in_corpus}?by=bob"),
            (f"{in_corpus}?by=alice", older, f"{in_corpus}?by=alice"),
            (in_corpus, older, f"{in_corpus}?by=alice"),
        ):
            with self.subTest(address):
                self.assertEqual(self.linked_by(self.alice, address), document)
                self.assertEqual(self.shown_to(self.reader), [(document.title, url)])
        self.assertIsNone(self.linked_by(self.alice, f"{in_corpus}?by=nobody"))
        self.assertEqual(self.shown_to(self.reader), [])

    def test_every_document_of_a_corpus_can_be_mentioned_by_who_works_on_it(self):
        """``alice`` has no grant on the plan of ``bob``, which was left out for them."""
        older, newer = self.share_a_slug()
        corpus = self.corpuses[self.alice]
        found = execute_as(
            self.alice, MENTION, corpus=to_global_id("CorpusType", corpus.pk)
        )
        self.assertEqual(
            sorted(
                (edge["node"]["title"], edge["node"]["linkCorpus"]["slug"])
                for edge in found["searchDocumentsForMention"]["edges"]
            ),
            [(older.title, "deals"), (newer.title, "deals")],
        )

    def test_a_document_is_named_to_those_who_read_it_through_the_corpus(self):
        document = self.documents[self.bob]
        Document.objects.filter(pk=document.pk).update(is_public=False)
        Corpus.objects.filter(pk=self.corpuses[self.bob].pk).update(is_public=False)
        set_permissions_for_obj_to_user(self.alice, self.corpuses[self.bob], [P.READ])
        address = "/d/bob/deals/lease"
        self.linked_by(self.bob, address, "/d/bob/lease")
        self.assertEqual(self.shown_to(self.alice), [("bob's lease", address)])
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

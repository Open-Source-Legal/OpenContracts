"""Every document of a corpus has an address there, whoever else uses its slug.

Document slugs are unique per creator only, and several people can add documents to a
corpus. Here Ann and Bob both write to Ann's corpus ``Deals``, and each adds an "NDA".
``test_document_addresses.py`` is about addresses that do not name the document's creator.
"""

from urllib.parse import parse_qs, urlsplit

from django.contrib.auth.models import AnonymousUser
from django.test import SimpleTestCase, TestCase, override_settings
from walls import barriers

from opencontractserver.annotations.models import Annotation
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import CorpusDocumentService
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.documents.services import DocumentAddressService
from opencontractserver.llms.tools.core_tools import create_markdown_link
from opencontractserver.tests.helpers import answer_as, execute_as
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.caml_rewrite import rewrite_oc_import_links
from opencontractserver.utils.frontend_paths import (
    document_creator_in,
    document_in_corpus_path,
)
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

OPEN = """
    query ($corpus: String!, $document: String!, $creator: String, $version: Int) {
        documentInCorpusBySlugs(
            userSlug: "ann", corpusSlug: $corpus, documentSlug: $document
            documentCreatorSlug: $creator, versionNumber: $version
        ) { id }
    }
"""
LISTED = """
    query ($corpus: String!) {
        documents(inCorpusWithId: $corpus) { edges { node { id slug creator { slug } } } }
    }
"""
PICKED = """
    query ($corpus: ID!) {
        searchDocumentsForMention(textSearch: "NDA", corpusId: $corpus) {
            edges { node { id linkCorpus(corpusId: $corpus) { slug } } }
        }
    }
"""
MENTIONED = """
    query ($id: ID!) { chatMessage(id: $id) { mentionedResources { id url link } } }
"""
PREVIEW = """
    query ($corpus: String!, $document: String!, $creator: String) {
        ogDocumentInCorpusMetadata(
            userSlug: "ann", corpusSlug: $corpus, documentSlug: $document
            documentCreatorSlug: $creator
        ) { title creatorName }
    }
"""

walls_enforced = override_settings(WALLS_ENFORCE_WALLS=True)


class FrontendPathTests(SimpleTestCase):
    """What the links look like, and how the creator is read back from them."""

    def path(self, **changes):
        return document_in_corpus_path(
            **{
                "corpus_creator_slug": "ann",
                "corpus_slug": "Deals",
                "document_slug": "NDA-2",
                "document_creator_slug": "bob",
                **changes,
            }
        )

    def test_a_link_into_a_corpus_names_the_creator_of_the_document(self):
        for changes, expected in (
            ({}, "/d/ann/Deals/NDA-2?creator=bob"),
            # Somebody else may have added an older document with the same slug.
            ({"document_creator_slug": "ann"}, "/d/ann/Deals/NDA-2?creator=ann"),
            ({"version_number": 3}, "/d/ann/Deals/NDA-2?creator=bob&v=3"),
            ({"annotation_id": 7}, "/d/ann/Deals/NDA-2?creator=bob&ann=7"),
            # Without the creator it could open the document of somebody else.
            ({"document_creator_slug": None}, None),
            ({"document_creator_slug": ""}, None),
            ({"document_slug": None}, None),
            ({"corpus_slug": ""}, None),
            ({"corpus_creator_slug": None}, None),
        ):
            with self.subTest(**changes):
                self.assertEqual(self.path(**changes), expected)

    def test_the_creator_is_read_back(self):
        for query, creator in (
            ("creator=bob", "bob"),
            ("ann=7&creator=bob&v=2", "bob"),
            ("creator=", None),
            ("v=2", None),
            ("", None),
        ):
            with self.subTest(query):
                self.assertEqual(document_creator_in(query), creator)


class OneSlugTwoDocumentsTests(TestCase):
    """Ann's "NDA" is the older one. The subclass turns that around."""

    first, second = "ann", "bob"

    def setUp(self):
        self.ann, self.bob, self.rita, self.otto = (
            User.objects.create_user(username=slug, slug=slug)
            for slug in ("ann", "bob", "rita", "otto")
        )
        self.users = {"ann": self.ann, "bob": self.bob}
        self.corpus = Corpus.objects.create(title="Deals", creator=self.ann)
        set_permissions_for_obj_to_user(self.bob, self.corpus, [P.READ, P.UPDATE])
        set_permissions_for_obj_to_user(self.rita, self.corpus, [P.READ])
        self.ndas = {}
        for slug in (self.first, self.second):
            self.ndas[slug] = self.add_nda(self.users[slug])
        # The situation under test: one corpus, two documents, one slug.
        self.assertEqual({nda.slug for nda in self.ndas.values()}, {"NDA-2"})
        self.readers = (self.ann, self.bob, self.rita)
        self.global_id = to_global_id("CorpusType", self.corpus.pk)

    def add_nda(self, user) -> Document:
        document, _, error = CorpusDocumentService.add_document_to_corpus(
            user, Document.objects.create(title="NDA", creator=user), self.corpus
        )
        assert document is not None, error
        return document

    def open(self, user, creator=None, version=None, document="NDA-2"):
        """What the web app opens at this address."""
        row = execute_as(
            user,
            OPEN,
            corpus=self.corpus.slug,
            document=document,
            creator=creator,
            version=version,
        )["documentInCorpusBySlugs"]
        return row and row["id"]

    def follow(self, user, url):
        """What the web app opens behind a link that the server wrote."""
        link = urlsplit(url)
        _, _, owner, corpus, slug = link.path.split("/")
        self.assertEqual((owner, corpus), ("ann", self.corpus.slug))
        query = parse_qs(link.query)
        version = query.get("v", [None])[0]
        return self.open(
            user, query["creator"][0], version and int(version), document=slug
        )

    @staticmethod
    def id_of(document):
        return to_global_id("DocumentType", document.pk)

    # -- Opening -----------------------------------------------------------------

    def test_every_reader_of_the_corpus_opens_both(self):
        for reader in self.readers:
            for creator, nda in self.ndas.items():
                with self.subTest(reader=reader.slug, creator=creator):
                    self.assertEqual(self.open(reader, creator), self.id_of(nda))

    def test_a_link_without_the_creator_still_opens_the_older_one(self):
        for reader in self.readers:
            for creator in (None, ""):
                with self.subTest(reader=reader.slug, creator=creator):
                    self.assertEqual(
                        self.open(reader, creator), self.id_of(self.ndas[self.first])
                    )

    def test_every_listed_document_opens_at_its_own_address(self):
        """What a click in the document list of the corpus does."""
        for reader in self.readers:
            rows = execute_as(reader, LISTED, corpus=self.global_id)["documents"]
            nodes = [edge["node"] for edge in rows["edges"]]
            self.assertEqual(len(nodes), 2)
            for node in nodes:
                with self.subTest(reader=reader.slug, creator=node["creator"]):
                    self.assertEqual(
                        self.open(reader, node["creator"]["slug"]), node["id"]
                    )

    def test_a_link_to_a_removed_document_does_not_open_the_other_one(self):
        gone = self.ndas[self.first]
        self.corpus.remove_document(document=gone, user=self.ann)
        for reader in self.readers:
            with self.subTest(reader=reader.slug):
                self.assertIsNone(self.open(reader, self.first))
                left = self.id_of(self.ndas[self.second])
                self.assertEqual(self.open(reader, self.second), left)
                self.assertEqual(self.open(reader), left)

    def test_a_version_is_one_of_the_document_that_is_named(self):
        """Versions from earlier releases can have different creators."""
        newest = {}
        for creator, nda in self.ndas.items():
            path = nda.path_records.get()
            uploader = self.users["bob" if creator == "ann" else "ann"]
            Document.objects.filter(pk=nda.pk).update(is_current=False)
            DocumentPath.objects.filter(pk=path.pk).update(is_current=False)
            newest[creator] = Document.objects.create(
                title="NDA, signed",
                creator=uploader,
                version_tree_id=nda.version_tree_id,
                parent=nda,
            )
            DocumentPath.objects.create(
                document=newest[creator],
                corpus=self.corpus,
                creator=uploader,
                path=path.path,
                parent=path,
                version_number=2,
            )
            set_permissions_for_obj_to_user(
                self.users[creator], newest[creator], [P.READ]
            )
        for creator, nda in self.ndas.items():
            with self.subTest(creator=creator):
                author = self.users[creator]
                self.assertEqual(self.open(author, creator, 1), self.id_of(nda))
                self.assertEqual(
                    self.open(author, creator, 2), self.id_of(newest[creator])
                )
                # The version menu leads from one to the other.
                versions = execute_as(
                    author,
                    """query ($id: ID!, $corpus: ID!) { document(id: $id) {
                        corpusVersions(corpusId: $corpus) {
                            versionNumber documentId documentSlug documentCreatorSlug
                    } } }""",
                    id=self.id_of(nda),
                    corpus=self.global_id,
                )["document"]["corpusVersions"]
                self.assertEqual(
                    [v["documentCreatorSlug"] for v in versions],
                    [creator, newest[creator].creator.slug],
                )
                for version in versions:
                    self.assertEqual(
                        self.open(
                            author,
                            version["documentCreatorSlug"],
                            version["versionNumber"],
                            document=version["documentSlug"],
                        ),
                        version["documentId"],
                    )

    # -- Not revealing anything --------------------------------------------------

    def answer(self, user, creator):
        """The whole response, in which nothing may tell one reason from another."""
        return answer_as(
            user, OPEN, corpus=self.corpus.slug, document="NDA-2", creator=creator
        )

    def test_hidden_and_missing_look_the_same(self):
        missing = self.answer(self.ann, "nobody")
        self.assertEqual(missing, {"data": {"documentInCorpusBySlugs": None}})
        for creator in ("ann", "bob", "rita", None):
            with self.subTest(creator=creator):
                self.assertEqual(self.answer(self.otto, creator), missing)
        self.assertEqual(self.answer(self.ann, "rita"), missing)
        # A document elsewhere is not in this corpus, also for its creator.
        Document.objects.create(title="Memo", slug="NDA-2", creator=self.rita)
        self.assertEqual(self.answer(self.rita, "rita"), missing)

    def test_a_wall_hides_the_one_behind_it(self):
        for creator, nda in self.ndas.items():
            other = self.second if creator == self.first else self.first
            wall = barriers.screen("Conflict", [self.rita], [nda])
            with self.subTest(walled=creator), walls_enforced:
                self.assertEqual(
                    self.answer(self.rita, creator), self.answer(self.rita, "nobody")
                )
                for address in (other, None):
                    self.assertEqual(
                        self.open(self.rita, address), self.id_of(self.ndas[other])
                    )
                # Ann gave Rita this link. It does not open something else instead.
                link = self.linked(self.ann, nda)
                self.assertIsNone(self.follow(self.rita, link))
                self.assertEqual(self.follow(self.ann, link), self.id_of(nda))
            wall.delete()

    # -- Links that the server writes --------------------------------------------

    @staticmethod
    def linked(user, row, kind="document"):
        link = create_markdown_link(kind, row.pk, user.pk)
        return link[link.index("](") + 2 : -1]

    def test_links_from_agents_lead_to_the_document_they_name(self):
        for creator, nda in self.ndas.items():
            annotation = Annotation.objects.create(
                document=nda, corpus=self.corpus, creator=nda.creator, raw_text="Term"
            )
            with self.subTest(creator=creator):
                for reader in self.readers:
                    self.assertEqual(
                        self.follow(reader, self.linked(reader, nda)), self.id_of(nda)
                    )
                with self.assertRaisesMessage(ValueError, "does not exist"):
                    self.linked(self.otto, nda)
                link = self.linked(self.rita, annotation, "annotation")
                self.assertEqual(self.follow(self.rita, link), self.id_of(nda))
                self.assertEqual(
                    parse_qs(urlsplit(link).query)["ann"], [str(annotation.pk)]
                )

    def test_a_message_can_mention_both(self):
        """From the @ menu, over the posted message, to where its readers get."""
        for author in (self.ann, self.bob):
            found = execute_as(author, PICKED, corpus=self.global_id)
            picked = {
                edge["node"]["id"]: edge["node"]["linkCorpus"]
                for edge in found["searchDocumentsForMention"]["edges"]
            }
            for nda in self.ndas.values():
                self.assertEqual(picked[self.id_of(nda)], {"slug": self.corpus.slug})

        thread = Conversation.objects.create(
            title="Terms",
            chat_with_corpus=self.corpus,
            conversation_type=ConversationTypeChoices.THREAD,
            creator=self.ann,
        )
        for creator, nda in self.ndas.items():
            address = f"/d/ann/{self.corpus.slug}/NDA-2?creator={creator}"
            posted = execute_as(
                self.ann,
                """mutation ($thread: String!, $text: String!) {
                    createThreadMessage(conversationId: $thread, content: $text) { ok }
                }""",
                thread=to_global_id("ConversationType", thread.pk),
                text=f"See [NDA]({address})",
            )
            self.assertTrue(posted["createThreadMessage"]["ok"])
            message = ChatMessage.objects.latest("pk")
            self.assertEqual(message.source_document, nda)
            for reader in self.readers:
                with self.subTest(creator=creator, reader=reader.slug):
                    (mention,) = execute_as(
                        reader, MENTIONED, id=to_global_id("MessageType", message.pk)
                    )["chatMessage"]["mentionedResources"]
                    self.assertEqual(
                        mention, {"id": str(nda.pk), "url": address, "link": address}
                    )
                    self.assertEqual(
                        self.follow(reader, mention["url"]), self.id_of(nda)
                    )

    def test_a_document_that_cannot_be_named_is_not_mistaken_for_the_other(self):
        """Its creator has no slug, as in accounts from before there were slugs."""
        nda = self.ndas[self.second]
        annotation = Annotation.objects.create(
            document=nda, corpus=self.corpus, creator=nda.creator, raw_text="Term"
        )
        User.objects.filter(pk=nda.creator.pk).update(slug="")
        thread = Conversation.objects.create(
            title="Terms", chat_with_corpus=self.corpus, creator=self.rita
        )
        written = f"/d/_/NDA-2?ann={annotation.pk}"
        message = ChatMessage.objects.create(
            conversation=thread, creator=self.rita, content=f"See [Term]({written})"
        )
        (mention,) = execute_as(
            self.rita,
            """query ($id: ID!) { chatMessage(id: $id) {
                mentionedResources { document { id url } } } }""",
            id=to_global_id("MessageType", message.pk),
        )["chatMessage"]["mentionedResources"]
        self.assertEqual(mention["document"], {"id": str(nda.pk), "url": written})

    def test_a_readme_from_an_import_links_to_the_imported_document(self):
        for creator, nda in self.ndas.items():
            annotation = Annotation.objects.create(
                document=nda, corpus=self.corpus, creator=self.ann, raw_text="Term"
            )
            text, _ = rewrite_oc_import_links(
                "[a](oc-import://document/nda.pdf) [b](oc-import://annotation/1)",
                self.corpus,
                {"nda.pdf": nda},
                {"1": annotation.pk},
            )
            links = [part.split(")")[0] for part in text.split("](")[1:]]
            self.assertEqual(len(links), 2)
            for link in links:
                with self.subTest(link):
                    self.assertEqual(self.follow(self.ann, link), self.id_of(nda))

    def test_a_link_preview_shows_the_document_that_the_link_opens(self):
        def preview(creator):
            return execute_as(
                AnonymousUser(),
                PREVIEW,
                corpus=self.corpus.slug,
                document="NDA-2",
                creator=creator,
            )["ogDocumentInCorpusMetadata"]

        self.assertIsNone(preview("bob"))
        Corpus.objects.filter(pk=self.corpus.pk).update(is_public=True)
        for creator, nda in self.ndas.items():
            Document.objects.filter(pk=nda.pk).update(
                is_public=True, title=f"NDA by {creator}"
            )
        for creator in self.ndas:
            with self.subTest(creator=creator):
                self.assertEqual(
                    preview(creator),
                    {"title": f"NDA by {creator}", "creatorName": creator},
                )
        self.assertEqual(preview(None)["creatorName"], self.first)
        self.assertIsNone(preview("nobody"))

    def test_many_addresses_take_one_query(self):
        addresses = [
            (self.corpus.pk, "NDA-2", creator) for creator in ("ann", "bob", None)
        ]
        with self.assertNumQueries(1):
            opened = DocumentAddressService.opened_by(self.rita, addresses)
            self.assertEqual(
                {address: opened[address].creator.slug for address in addresses},
                dict(zip(addresses, ("ann", "bob", self.first))),
            )


class OwnersDocumentIsNewerTests(OneSlugTwoDocumentsTests):
    """Bob added his "NDA" first, so the address alone does not mean Ann's, although
    the corpus is hers."""

    first, second = "bob", "ann"

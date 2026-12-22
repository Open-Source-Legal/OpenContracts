"""How a name, key or URI that a caller supplies is matched to a stored object."""

import asyncio
import json
import sys
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from mcp.shared.exceptions import MCPError

from opencontractserver.annotations.models import AuthorityNamespace
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import CorpusService
from opencontractserver.documents.models import Document
from opencontractserver.enrichment.authorities import find_authority_target
from opencontractserver.mcp.server import create_scoped_mcp_server
from opencontractserver.mcp.tools import get_corpus_info, list_documents
from opencontractserver.pipeline.utils import get_component_by_name

User = get_user_model()


class CorpusSlugTests(TestCase):
    """A slug is unique per creator, so two visible corpuses can share one."""

    def setUp(self):
        self.first, self.second = (
            User.objects.create_user(username=name) for name in ("first", "second")
        )
        self.older, self.newer = (
            Corpus.objects.create(
                title=f"Deals of {user}", slug="deals", creator=user, is_public=True
            )
            for user in (self.first, self.second)
        )

    def test_own_corpus_comes_first_then_the_oldest(self):
        for user, expected in (
            (self.first, self.older),
            (self.second, self.newer),
            (AnonymousUser(), self.older),
        ):
            self.assertEqual(CorpusService.get_by_slug(user, "deals"), expected)

    def test_unreadable_corpuses_do_not_take_the_slug(self):
        Corpus.objects.filter(pk=self.older.pk).update(is_public=False)
        self.assertEqual(
            CorpusService.get_by_slug(AnonymousUser(), "deals"), self.newer
        )
        Corpus.objects.filter(pk=self.newer.pk).update(is_public=False)
        with self.assertRaises(Corpus.DoesNotExist):
            CorpusService.get_by_slug(AnonymousUser(), "deals")

    def test_mcp_tools_agree_on_the_corpus(self):
        self.newer.add_document(
            document=Document.objects.create(title="Lease", creator=self.second),
            user=self.second,
        )
        for user, title, count in (
            (self.first, "Deals of first", 0),
            (self.second, "Deals of second", 1),
        ):
            self.assertEqual(get_corpus_info("deals", user=user)["title"], title)
            self.assertEqual(list_documents("deals", user=user)["total_count"], count)


class ScopedServerTests(TransactionTestCase):
    """A corpus endpoint serves that corpus, whatever URI it is asked for."""

    def read(self, server, uri):
        handler = server.get_request_handler("resources/read").handler
        result = asyncio.run(handler(None, SimpleNamespace(uri=uri)))
        return json.loads(result.contents[0].text)

    def test_resources_of_other_corpuses(self):
        owner = User.objects.create_user(username="owner")
        for slug in ("deals", "leases"):
            Corpus.objects.create(title=slug, slug=slug, creator=owner, is_public=True)
        server = create_scoped_mcp_server("deals")
        self.assertEqual(self.read(server, "corpus://deals")["title"], "deals")
        for uri in (
            "corpus://leases",
            "document://leases/any",
            "annotation://leases/any/1",
            "thread://leases/threads/1",
            "no-such-scheme://deals",
        ):
            with self.subTest(uri=uri), self.assertRaisesRegex(
                MCPError, "not a resource of 'deals'"
            ):
                self.read(server, uri)


class ComponentPathTests(SimpleTestCase):
    """Exports and corpuses name components by path."""

    def test_only_component_modules_are_imported(self):
        # Shipped with Python, and nothing here uses it.
        self.assertNotIn("antigravity", sys.modules)
        with self.assertRaisesRegex(ValueError, "not found"):
            get_component_by_name("antigravity.Processor")
        self.assertNotIn("antigravity", sys.modules)

    def test_components_are_found_by_path(self):
        path = "opencontractserver.pipeline.parsers.oc_text_parser.TxtParser"
        self.assertEqual(get_component_by_name(path).__name__, "TxtParser")

    def test_a_path_must_name_a_component(self):
        with self.assertRaisesRegex(ValueError, "not found"):
            get_component_by_name("opencontractserver.corpuses.models.Corpus")


class AuthorityPreferenceTests(TestCase):
    """Any document can carry an authority's key, so the source matters."""

    KEY = "dgcl:145"

    def setUp(self):
        self.stranger, self.reader, self.curator = (
            User.objects.create_user(username=name)
            for name in ("stranger", "reader", "curator")
        )

    def authority(self, creator):
        corpus = Corpus.objects.create(
            title=f"Statutes of {creator}", creator=creator, is_public=True
        )
        document = corpus.add_document(
            document=Document.objects.create(
                title="Section 145",
                creator=creator,
                is_public=True,
                custom_meta={"canonical_key": self.KEY, "authority": "dgcl"},
            ),
            user=creator,
        )[0]
        return corpus, document

    def test_registered_corpus_then_own_document_then_oldest(self):
        _, oldest = self.authority(self.stranger)
        self.assertEqual(find_authority_target(self.KEY, self.reader), oldest)

        _, own = self.authority(self.reader)
        self.assertEqual(find_authority_target(self.KEY, self.reader), own)

        corpus, registered = self.authority(self.curator)
        AuthorityNamespace.objects.update_or_create(
            prefix="dgcl",
            defaults={
                "display_name": "DGCL",
                "authority_corpus": corpus,
                "is_global": False,
            },
        )
        for key in (self.KEY, "dgcl:145(a)", "dgcl"):
            for user in (self.reader, self.stranger):
                self.assertEqual(find_authority_target(key, user), registered)

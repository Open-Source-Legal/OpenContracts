"""How a name, key or URI that a caller supplies is matched to a stored object."""

import asyncio
import json
import sys
from threading import Thread
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.db import connection, transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from mcp.shared.exceptions import MCPError

from opencontractserver.annotations.models import (
    TOKEN_LABEL,
    Annotation,
    AnnotationLabel,
    AuthorityNamespace,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import CorpusService
from opencontractserver.documents.models import Document
from opencontractserver.enrichment.authorities import find_authority_target
from opencontractserver.feedback.models import UserFeedback
from opencontractserver.feedback.services import UserFeedbackService
from opencontractserver.mcp.memory import get_corpus_memory
from opencontractserver.mcp.server import create_scoped_mcp_server, mcp_server
from opencontractserver.mcp.tools import get_corpus_info, list_documents
from opencontractserver.pipeline.utils import get_component_by_name
from opencontractserver.tests.helpers import execute_as
from opencontractserver.utils.corpus_forking import build_fork_corpus_task
from opencontractserver.utils.ids import to_global_id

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

    def test_own_corpus_comes_first(self):
        for user, expected in ((self.first, self.older), (self.second, self.newer)):
            self.assertEqual(CorpusService.get_by_slug(user, "deals"), expected)

    def test_other_peoples_corpuses_are_not_chosen_between(self):
        for user in (User.objects.create_user(username="third"), AnonymousUser()):
            with self.assertRaisesRegex(Corpus.MultipleObjectsReturned, "'deals'"):
                CorpusService.get_by_slug(user, "deals")

    def test_public_search(self):
        url = "/api/search/?q=lease&corpus=deals"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 409)
        self.assertIn("share the slug 'deals'", response.json()["error"])
        Corpus.objects.filter(pk=self.older.pk).update(is_public=False)
        self.assertEqual(self.client.get(url).status_code, 200)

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
        Corpus.objects.filter(pk=self.newer.pk).update(memory_enabled=True)
        for user, title, count in (
            (self.first, "Deals of first", 0),
            (self.second, "Deals of second", 1),
        ):
            self.assertEqual(get_corpus_info("deals", user=user)["title"], title)
            self.assertEqual(list_documents("deals", user=user)["total_count"], count)
            self.assertEqual(
                get_corpus_memory("deals", user=user)["memory_enabled"], bool(count)
            )


class ScopedServerTests(TransactionTestCase):
    """A corpus endpoint serves that corpus, whatever URI it is asked for."""

    def request(self, server, method, **params):
        handler = server.get_request_handler(method).handler
        return asyncio.run(handler(None, SimpleNamespace(**params)))

    def read(self, server, uri):
        result = self.request(server, "resources/read", uri=uri)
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

    def test_shared_slug_is_refused_with_a_reason(self):
        for name in ("one", "two"):
            Corpus.objects.create(
                title=name,
                slug="deals",
                creator=User.objects.create_user(username=name),
                is_public=True,
            )
        scoped = create_scoped_mcp_server("deals")
        for server, name, arguments in (
            (scoped, "get_corpus_info", {}),
            (scoped, "get_corpus_memory", {}),
            (mcp_server, "list_documents", {"corpus_slug": "deals"}),
        ):
            with self.subTest(tool=name):
                result = self.request(
                    server, "tools/call", name=name, arguments=arguments
                )
                self.assertTrue(result.is_error)
                self.assertIn("share the slug 'deals'", result.content[0].text)
        for method in ("resources/read", "resources/list"):
            with self.subTest(method=method), self.assertRaisesRegex(
                MCPError, "share the slug 'deals'"
            ):
                self.request(scoped, method, uri="corpus://deals")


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

    def test_a_fork_does_not_take_over_its_source(self):
        """Readers of the citing corpus may not be able to open the fork."""
        corpus, document = self.authority(self.curator)
        fork_id = build_fork_corpus_task(corpus.pk, self.reader).apply().get()
        self.assertTrue(
            Document.objects.filter(
                path_records__corpus=fork_id, custom_meta__canonical_key=self.KEY
            ).exists()
        )
        self.assertEqual(find_authority_target(self.KEY, self.reader), document)


class ReviewCase(TransactionTestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="owner")
        self.colleague = User.objects.create_user(username="colleague")
        self.corpus = Corpus.objects.create(
            title="Deals", creator=self.owner, is_public=True, allow_comments=True
        )
        document = self.corpus.add_document(
            document=Document.objects.create(title="Lease", creator=self.owner),
            user=self.owner,
        )[0]
        self.annotation = Annotation.objects.create(
            document=document,
            corpus=self.corpus,
            creator=self.owner,
            raw_text="Rent",
            annotation_label=AnnotationLabel.objects.create(
                text="Term", label_type=TOKEN_LABEL, creator=self.owner
            ),
        )

    def review(self, user, approve):
        review = (
            UserFeedbackService.approve_annotation
            if approve
            else UserFeedbackService.reject_annotation
        )
        result = review(user, self.annotation.pk, comment=f"By {user}")
        self.assertTrue(result.ok, result.error)
        return result.value


class ReviewTests(ReviewCase, TestCase):
    """Each reviewer has their own review of an annotation."""

    def reviews(self):
        data = execute_as(
            self.owner,
            """query ($id: ID!) { annotation(id: $id) { userFeedback {
                edges { node { approved rejected comment } }
            } } }""",
            id=to_global_id("AnnotationType", self.annotation.pk),
        )
        return [
            (node["approved"], node["comment"])
            for node in (
                edge["node"] for edge in data["annotation"]["userFeedback"]["edges"]
            )
        ]

    def test_reviews_are_kept_side_by_side_with_the_latest_last(self):
        own = self.review(self.owner, True)
        self.assertEqual(self.review(self.colleague, False).creator, self.colleague)
        self.assertEqual(self.reviews(), [(True, "By owner"), (False, "By colleague")])
        # A second look updates the reviewer's own row and makes it the latest.
        self.assertEqual(self.review(self.owner, False).pk, own.pk)
        self.assertEqual(self.reviews(), [(False, "By colleague"), (False, "By owner")])

    def test_a_stored_duplicate_does_not_block_the_reviewer(self):
        stored = {"commented_annotation": self.annotation, "creator": self.owner}
        UserFeedback.objects.create(**stored)
        latest = UserFeedback.objects.create(**stored)
        self.assertEqual(self.review(self.owner, True).pk, latest.pk)
        self.assertEqual(self.reviews()[-1], (True, "By owner"))


class ReviewRaceTests(ReviewCase):
    def test_two_clicks_at_once_make_one_review(self):
        updated = []

        def click_again():
            updated.append(self.review(self.owner, True))
            connection.close()

        second = Thread(target=click_again)
        with transaction.atomic():
            created = self.review(self.owner, True)
            second.start()
            second.join(1)
        second.join()
        self.assertEqual(updated, [created])

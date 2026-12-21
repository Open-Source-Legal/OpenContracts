"""Searches that embed a query on every call have a request budget."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.test import Client as HttpClient
from django.test import RequestFactory, TestCase, override_settings

from config.graphql.schema import schema
from config.graphql.testing import Client
from config.ratelimit.engine import parse_rate
from config.ratelimit.rates import RateLimits, get_tier_adjusted_rate
from opencontractserver.discovery.views import SEARCH_API_RATE
from opencontractserver.llms.vector_stores.core_conversation_vector_stores import (
    CoreChatMessageVectorStore,
    CoreConversationVectorStore,
)
from opencontractserver.llms.vector_stores.core_relationship_vector_store import (
    CoreRelationshipVectorStore,
)
from opencontractserver.llms.vector_stores.core_vector_stores import (
    CoreAnnotationVectorStore,
)

User = get_user_model()

# One query per embedding-backed GraphQL search, and the store call it makes.
SEARCHES = {
    "semanticSearch": (
        '{ semanticSearch(query: "rent") { similarityScore } }',
        (CoreAnnotationVectorStore, "global_search"),
    ),
    "semanticSearchRelationships": (
        '{ semanticSearchRelationships(query: "rent") { similarityScore } }',
        (CoreRelationshipVectorStore, "search"),
    ),
    "searchConversations": (
        '{ searchConversations(query: "rent") { edges { node { id } } } }',
        (CoreConversationVectorStore, "search"),
    ),
    "searchMessages": (
        '{ searchMessages(query: "rent") { id } }',
        (CoreChatMessageVectorStore, "search"),
    ),
}


@override_settings(RATELIMIT_DISABLE=False)
class SearchRequestBudgetTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        # Freeze the clock so a test cannot straddle two rate windows.
        clock = patch("config.ratelimit.engine.time")
        clock.start().time.return_value = 1_000_000.0
        self.addCleanup(clock.stop)
        self.user = User.objects.create_user(username="budget-user")

    def refusals(self, user, query, store, calls, address="198.51.100.1"):
        """Run ``query`` ``calls`` times as ``user``; say which runs were refused."""
        request = RequestFactory().post("/graphql/", REMOTE_ADDR=address)
        request.user = user
        client = Client(schema, context_value=request)
        with patch.object(*store, return_value=[]):
            results = [client.execute(query) for _ in range(calls)]
        return ["Limit exceeded" in str(r.get("errors")) for r in results]

    def budget(self, user, base):
        """Requests ``user`` may make per window when the category allows ``base``."""
        return parse_rate(get_tier_adjusted_rate(user, base))[0]

    def test_each_embedding_search_stops_at_its_budget(self):
        allowed = self.budget(self.user, "2/m")
        with patch.object(RateLimits, "READ_MEDIUM", "2/m"):
            for name, (query, store) in SEARCHES.items():
                with self.subTest(search=name):
                    self.assertEqual(
                        self.refusals(self.user, query, store, calls=allowed + 1),
                        [False] * allowed + [True],
                    )

    def test_a_spent_budget_stops_one_search_for_one_person(self):
        allowed = self.budget(self.user, "2/m")
        other = User.objects.create_user(username="budget-other")
        spent_query, spent_store = SEARCHES["semanticSearch"]
        with patch.object(RateLimits, "READ_MEDIUM", "2/m"):
            spent = self.refusals(self.user, spent_query, spent_store, allowed + 1)
            self.assertTrue(spent[-1])
            # The other searches keep their own budgets...
            for name, (query, store) in SEARCHES.items():
                if name != "semanticSearch":
                    with self.subTest(search=name):
                        self.assertEqual(
                            self.refusals(self.user, query, store, calls=1), [False]
                        )
            # ...and so does everyone else.
            self.assertEqual(
                self.refusals(other, spent_query, spent_store, calls=1), [False]
            )

    def test_a_visitor_gets_the_base_budget_for_conversation_search(self):
        query, store = SEARCHES["searchConversations"]
        with patch.object(RateLimits, "READ_MEDIUM", "2/m"):
            refused = self.refusals(AnonymousUser(), query, store, calls=3)
            self.assertEqual(refused, [False, False, True])
            elsewhere = self.refusals(
                AnonymousUser(), query, store, calls=1, address="198.51.100.2"
            )
            self.assertEqual(elsewhere, [False])

    def test_the_public_search_endpoint_answers_429_past_its_budget(self):
        budget, _ = parse_rate(SEARCH_API_RATE)
        http = HttpClient()
        statuses = {http.get("/api/search/?q=rent").status_code for _ in range(budget)}
        self.assertEqual(statuses, {200})
        refused = http.get("/api/search/?q=rent")
        self.assertEqual(refused.status_code, 429)
        self.assertIn("Retry-After", refused.headers)

    def test_the_public_search_budget_is_per_address(self):
        budget, _ = parse_rate(SEARCH_API_RATE)
        http = HttpClient()
        for _ in range(budget + 1):
            http.get("/api/search/?q=rent", REMOTE_ADDR="203.0.113.7")
        elsewhere = http.get("/api/search/?q=rent", REMOTE_ADDR="203.0.113.8")
        self.assertEqual(elsewhere.status_code, 200)

"""Every mutation has a rate limit, whether on its field or inside its resolver."""

from typing import Any
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings
from graphql import (
    GraphQLEnumType,
    GraphQLInputObjectType,
    GraphQLList,
    GraphQLNonNull,
    get_named_type,
    is_leaf_type,
)

from config.graphql.schema import schema
from config.graphql.testing import Client
from config.ratelimit.rates import RateLimits, get_tier_adjusted_rate, parse_rate
from opencontractserver.utils.ids import to_global_id

User = get_user_model()
SAMPLES = {
    "Int": 1,
    "Float": 1.0,
    "Boolean": True,
    "UUID": "0" * 32,
    "JSONString": "{}",
    "DateTime": "2030-01-01T00:00:00Z",
}


def sample(kind: Any) -> Any:
    """A value that a argument of this type takes."""
    if isinstance(kind, GraphQLNonNull):
        return sample(kind.of_type)
    if isinstance(kind, GraphQLList):
        return [sample(kind.of_type)]
    if isinstance(kind, GraphQLEnumType):
        return next(iter(kind.values))
    if isinstance(kind, GraphQLInputObjectType):
        return {
            name: sample(field.type)
            for name, field in kind.fields.items()
            if isinstance(field.type, GraphQLNonNull)
        }
    return SAMPLES.get(kind.name, to_global_id("Type", 1))


def call_of(name: str, field: Any) -> tuple[str, dict[str, Any]]:
    """An operation that calls the mutation with all of its arguments."""
    kinds = {argument: each.type for argument, each in field.args.items()}
    declared = ", ".join(f"${key}: {kind}" for key, kind in kinds.items())
    passed = ", ".join(f"{key}: ${key}" for key in kinds)
    selection = "" if is_leaf_type(get_named_type(field.type)) else " { __typename }"
    query = (
        f"mutation {f'({declared})' if declared else ''} "
        f"{{ {name}{f'({passed})' if passed else ''}{selection} }}"
    )
    return query, {key: sample(kind) for key, kind in kinds.items()}


@override_settings(RATELIMIT_DISABLE=False)
class MutationRateLimitTests(TestCase):
    maxDiff = None

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def run_as(self, user, query, variables):
        request = RequestFactory().post("/graphql/")
        request.user = user
        return Client(schema).execute(query, variables=variables, context_value=request)

    def test_each_of_them_has_a_limit(self):
        """Whoever has spent it gets no further."""
        # An administrator, so that nothing refuses the call before the limit does.
        admin = User.objects.create_superuser(username="admin", password="x")
        without = []
        assert schema._schema.mutation_type is not None
        fields = schema._schema.mutation_type.fields
        with patch(
            "config.ratelimit.decorators.is_rate_limited", return_value=True
        ) as limited:
            for name, field in fields.items():
                limited.reset_mock()
                result = self.run_as(admin, *call_of(name, field))
                messages = [e["message"] for e in result.get("errors", ())]
                if not any(m.startswith("Limit exceeded") for m in messages):
                    without.append((name, messages))
        self.assertEqual(without, [])

    def test_spending_one_limit(self):
        person = User.objects.create_user(username="person", password="x")
        other = User.objects.create_user(username="other", password="x")
        delete = "mutation { deleteMultipleDocuments(documentIdsToDelete: []) { ok } }"
        # With the same limit, so that a count they shared would be spent as well.
        create = """mutation ($id: String!) {
            linkDocumentsToCorpus(corpusId: $id, documentIds: []) { ok }
        }"""
        corpus = {"id": to_global_id("CorpusType", 1)}
        allowed, _ = parse_rate(get_tier_adjusted_rate(person, RateLimits.WRITE_MEDIUM))
        with patch("config.ratelimit.engine.time") as clock:
            clock.time.return_value = 1_000_000
            for _ in range(allowed):
                self.assertNotIn("errors", self.run_as(person, delete, {}))
            refused = self.run_as(person, delete, {})
            self.assertIn("Limit exceeded", refused["errors"][0]["message"])
            # Neither another mutation nor another person pays for it.
            self.assertNotIn("errors", self.run_as(person, create, corpus))
            self.assertNotIn("errors", self.run_as(other, delete, {}))
            clock.time.return_value += 60
            self.assertNotIn("errors", self.run_as(person, delete, {}))

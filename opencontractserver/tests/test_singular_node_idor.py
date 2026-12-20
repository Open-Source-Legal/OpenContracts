"""Ensure every model-backed Relay lookup has a visibility policy.

Unregistered policies deny access at runtime. Detect missing registrations
when adding a connection or a singular lookup.
"""

from __future__ import annotations

import re
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import TestCase

from config.graphql.core.relay import get_registry_entry
from config.graphql.schema import schema
from config.graphql.testing import Client
from opencontractserver.users.models import User, UserExport
from opencontractserver.utils.ids import to_global_id

# ``get_user_model()`` returns the same concrete ``User`` imported above; the
# alias keeps the ``User.objects`` calls below reading like the rest of the
# suite while the concrete import above is what mypy uses for annotations.
assert get_user_model() is User

_GRAPHQL_DIR = Path(__file__).resolve().parents[2] / "config" / "graphql"
_NODE_CALL = re.compile(
    r'get_node_from_global_id\(\s*info,\s*id,\s*only_type_name="([A-Za-z_]+)"\s*\)'
)


def _types_resolved_via_node_fallback() -> set[str]:
    names: set[str] = set()
    for path in _GRAPHQL_DIR.glob("*.py"):
        names.update(_NODE_CALL.findall(path.read_text()))
    return names


class SingularNodeIDORStructureTests(TestCase):
    def test_every_connection_target_has_queryset_policy(self) -> None:
        targets = {
            name
            for path in _GRAPHQL_DIR.glob("*.py")
            for name in re.findall(r'\bnode_type_name="(\w+)"', path.read_text())
        }
        self.assertIn("MessageType", targets)
        for name in sorted(targets):
            with self.subTest(type=name):
                entry = get_registry_entry(name)
                if entry and entry.model:
                    self.assertIsNotNone(entry.get_queryset)

    def test_every_get_node_target_has_permission_hook(self) -> None:
        """Each singular lookup must declare a node or queryset policy."""
        offenders = []
        targets = _types_resolved_via_node_fallback()
        # Sanity: the scan must actually find the singular resolvers.
        self.assertIn("MessageType", targets)
        self.assertIn("DatacellType", targets)
        for type_name in sorted(targets):
            entry = get_registry_entry(type_name)
            if entry is None or entry.model is None:
                # Non-model types never hit the ORM fallback.
                continue
            if entry.get_node is None and entry.get_queryset is None:
                offenders.append(type_name)
        self.assertEqual(
            offenders,
            [],
            f"Missing get_node/get_queryset policy on {offenders}",
        )


class SingularNodeIDORBehaviorTests(TestCase):
    owner: User
    attacker: User
    export: UserExport

    @classmethod
    def setUpTestData(cls) -> None:
        cls.owner = User.objects.create_user(username="owner", password="pw")
        cls.attacker = User.objects.create_user(username="attacker", password="pw")
        cls.export = UserExport.objects.create(creator=cls.owner, name="private export")

    def test_connection_rejects_unknown_or_mismatched_model_policy(self):
        from types import SimpleNamespace

        from config.graphql.core.relay import apply_type_get_queryset

        info = SimpleNamespace(context=SimpleNamespace(user=self.owner))
        rows = UserExport.objects.filter(pk=self.export.pk)
        self.assertTrue(rows.exists())
        for name in ("UnknownType", "DocumentType"):
            with self.subTest(name=name), self.assertNumQueries(0):
                scoped = apply_type_get_queryset(name, rows, info)
                self.assertFalse(scoped.exists())

    def test_unregistered_reference_cannot_fall_back_to_cached_relation(self):
        from types import SimpleNamespace

        from config.graphql.core.relay import resolve_visible_fk

        info = SimpleNamespace(context=SimpleNamespace(user=self.attacker))
        row = SimpleNamespace(export_id=self.export.pk, export=self.export)
        with self.assertNumQueries(0):
            self.assertIsNone(resolve_visible_fk(row, info, "export_id", "UnknownType"))

    def test_model_registration_alone_does_not_authorize_node_or_reference(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from config.graphql.core import relay

        name = "UnscopedExport"
        entry = relay.TypeRegistryEntry(name, object, UserExport)
        info = SimpleNamespace(context=SimpleNamespace(user=self.owner))
        row = SimpleNamespace(export_id=self.export.pk)
        with patch.dict(relay._TYPE_REGISTRY, {name: entry}), self.assertNumQueries(0):
            with self.assertRaises(UserExport.DoesNotExist):
                relay.get_node_from_global_id(info, to_global_id(name, self.export.pk))
            self.assertIsNone(relay.resolve_visible_fk(row, info, "export_id", name))

    def _fetch_userexport_as(self, user):
        return Client(schema).execute(
            """
            query ($id: ID!) {
              userexport(id: $id) { id }
            }
            """,
            variables={"id": to_global_id("UserExportType", self.export.pk)},
            context_value=type("Ctx", (), {"user": user})(),
        )

    def test_non_owner_cannot_fetch_private_userexport_by_id(self) -> None:
        result = self._fetch_userexport_as(self.attacker)
        self.assertIsNone(
            result.get("data", {}).get("userexport"),
            "attacker fetched the owner's private UserExport by forged global id",
        )

    def test_owner_can_fetch_own_userexport_by_id(self) -> None:
        result = self._fetch_userexport_as(self.owner)
        node = result.get("data", {}).get("userexport")
        self.assertIsNotNone(node, f"owner denied their own export: {result}")
        self.assertEqual(node["id"], to_global_id("UserExportType", self.export.pk))

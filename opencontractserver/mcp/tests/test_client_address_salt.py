"""Hashed client addresses cannot be traced back or compared between installations.

There are only about four billion IPv4 addresses, so whoever knows the salt can hash
them all and look an address up. The requests go through the real MCP application;
the events are what PostHog would get.
"""

import hashlib
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import OperationalError
from django.test import TransactionTestCase, override_settings

from opencontractserver.corpuses.models import Corpus
from opencontractserver.mcp import telemetry
from opencontractserver.mcp.tests.test_corpus_identity import (
    _ScopedEndpointClient,
    events_sent_to_posthog,
)
from opencontractserver.users.models import Installation

CLIENT = "127.0.0.1"  # where httpx says its in-process requests come from
FORMER_PUBLIC_SALT = "opencontracts-default-ip-salt-change-in-production"


def hashed_with(salt: str) -> str:
    digest = hashlib.sha256(f"{salt}:{CLIENT}".encode()).hexdigest()
    return digest[: telemetry.IP_HASH_LENGTH]


@override_settings(TELEMETRY_IP_SALT="")
class ClientAddressSaltTest(_ScopedEndpointClient, TransactionTestCase):
    def setUp(self):
        owner = get_user_model().objects.create_user(
            username="Pat-Owner", slug="Pat-Owner", password="testpass123"
        )
        Corpus.objects.create(
            title="Open room", slug="Open-room", creator=owner, is_public=True
        )
        self.addCleanup(self.start_process)
        self.installation = self.install()

    def start_process(self) -> None:
        """A new server process has not read the salt yet."""
        telemetry._installation_ip_salt.cache_clear()

    def install(self) -> Installation:
        Installation.objects.all().delete()
        self.start_process()
        return Installation.get()

    def hashes_sent(self) -> list[str | None]:
        """The hash in each event that one tool call sends to PostHog."""
        with events_sent_to_posthog() as events:
            [(status, _)] = self.post(
                (None, "Open-room", *self.call("get_corpus_info"))
            )
        self.assertEqual(status, 200)
        self.assertEqual(
            sorted(event["event"] for event in events),
            ["opencontracts.mcp_request", "opencontracts.mcp_tool_call"],
        )
        sent = json.dumps(events)
        self.assertNotIn(CLIENT, sent)
        for salt in Installation.objects.values_list("telemetry_ip_salt", flat=True):
            self.assertNotIn(salt, sent)
        return [event["properties"].get("client_ip_hash") for event in events]

    def test_address_is_hashed_with_the_installations_own_salt(self):
        salt = self.installation.telemetry_ip_salt
        self.assertEqual(len(bytes.fromhex(salt)), 32)
        sent = self.hashes_sent()
        self.assertEqual(sent, [hashed_with(salt)] * 2)
        self.assertNotIn(hashed_with(FORMER_PUBLIC_SALT), sent)

    def test_hash_is_the_same_after_a_restart_but_not_in_another_installation(self):
        first = self.hashes_sent()
        self.start_process()
        self.assertEqual(self.hashes_sent(), first)
        self.install()
        self.assertNotIn(first[0], self.hashes_sent())

    @override_settings(TELEMETRY_IP_SALT="our-own-secret")
    def test_a_configured_salt_is_used_instead(self):
        self.assertEqual(self.hashes_sent(), [hashed_with("our-own-secret")] * 2)

    def test_no_hash_is_sent_while_the_salt_cannot_be_read(self):
        """The request is answered all the same, and the next one tries again."""
        unreadable = patch.object(Installation, "get", side_effect=OperationalError)
        with unreadable, self.assertLogs(telemetry.logger, "WARNING"):
            self.assertEqual(self.hashes_sent(), [None, None])
        salt = self.installation.telemetry_ip_salt
        self.assertEqual(self.hashes_sent(), [hashed_with(salt)] * 2)

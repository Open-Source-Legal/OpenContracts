"""Coverage for opencontractserver.users.tasks under USE_AUTH0=True.

The Auth0-sync celery tasks are only defined when ``settings.USE_AUTH0`` is
truthy at import time. We exercise ``get_new_auth0_token`` end-to-end here so
the ``request_data`` payload construction is hit by coverage and the happy
path / error path is locked in.
"""

import importlib
import json
from types import ModuleType
from typing import ClassVar
from unittest.mock import MagicMock, patch

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from config.graphql_auth0_auth.utils import get_auth0_user_from_token
from opencontractserver.users.models import Auth0APIToken

User = get_user_model()


def _reload_users_tasks():
    """Re-import users.tasks so its module-level USE_AUTH0 gate is re-evaluated.

    The conditional task definitions live behind ``if settings.USE_AUTH0:``
    blocks at module scope, so toggling ``USE_AUTH0`` via ``override_settings``
    is not enough by itself — the module must be reloaded with the new value
    in place for the celery task callables to actually exist.

    The ``xdist_group`` marker on the test class (see below) pins every
    test that triggers a reload onto the same xdist worker, so a sibling
    suite importing ``users.tasks`` on a different worker can never observe
    the reloaded module mid-flight. The marker is the contract; this
    function just executes the reload.
    """
    import opencontractserver.users.tasks as users_tasks

    return importlib.reload(users_tasks)


@pytest.mark.xdist_group(name="users_tasks_reload")
@override_settings(USE_AUTH0=True)
class GetNewAuth0TokenTaskTests(TestCase):
    """Targeted coverage for ``get_new_auth0_token`` request-payload assembly."""

    users_tasks: ClassVar[ModuleType]

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.users_tasks = _reload_users_tasks()

    @classmethod
    def tearDownClass(cls):
        # Restore module to its USE_AUTH0=False import state so subsequent
        # tests aren't accidentally exposed to Auth0-gated task definitions.
        with override_settings(USE_AUTH0=False):
            _reload_users_tasks()
        super().tearDownClass()

    @patch("opencontractserver.users.tasks.requests.post")
    def test_request_data_is_posted_and_token_persisted(self, mock_post):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.text = json.dumps(
            {"access_token": "fake-token-abc", "expires_in": 3600}
        )
        mock_post.return_value = mock_response

        token = self.users_tasks.get_new_auth0_token()

        self.assertEqual(token, "fake-token-abc")
        mock_post.assert_called_once()
        _, kwargs = mock_post.call_args
        payload = kwargs["json"]
        # All four required Auth0 M2M keys must be on the wire.
        self.assertEqual(
            set(payload.keys()),
            {"grant_type", "client_id", "client_secret", "audience"},
        )
        self.assertEqual(
            payload["audience"], f"https://{settings.AUTH0_DOMAIN}/api/v2/"
        )

        stored = Auth0APIToken.objects.get(token="fake-token-abc")
        # ``timezone.now()`` matches the field's tz-awareness regardless of
        # ``USE_TZ`` setting (aware when True, naive when False), so it
        # compares cleanly with whatever the field returned.
        self.assertIsNotNone(stored.expiration_Date)
        self.assertGreater(stored.expiration_Date, timezone.now())

    @patch("opencontractserver.users.tasks.requests.post")
    def test_non_200_response_returns_none_without_persisting(self, mock_post):
        mock_response = MagicMock()
        mock_response.status_code = 500
        mock_response.text = "boom"
        mock_post.return_value = mock_response

        token_count_before = Auth0APIToken.objects.count()
        token = self.users_tasks.get_new_auth0_token()

        self.assertIsNone(token)
        self.assertEqual(Auth0APIToken.objects.count(), token_count_before)

    @patch("opencontractserver.users.tasks.requests.get")
    def test_get_user_details_async_returns_parsed_response(self, mock_get):
        # ``get_user_details_async`` is defined inside the same
        # ``if settings.USE_AUTH0:`` block as ``get_new_auth0_token``, so
        # it only exists with USE_AUTH0=True. Exercise the header
        # construction + Auth0 GET so the patch-coverage line that
        # assembles the bearer-token headers is hit.
        mock_response = MagicMock()
        mock_response.text = json.dumps({"user_id": "auth0|abc", "email": "x@y.z"})
        mock_get.return_value = mock_response

        details = self.users_tasks.get_user_details_async(
            "bearer-token-xyz", "auth0|abc"
        )

        self.assertEqual(details["user_id"], "auth0|abc")
        mock_get.assert_called_once()
        # The Authorization header must use the supplied bearer token.
        _, kwargs = mock_get.call_args
        headers = kwargs.get("headers", {})
        self.assertEqual(headers.get("Authorization"), "Bearer bearer-token-xyz")

    def sync(self, user, **profile):
        self.users_tasks.apply_data_to_user(profile, user.username)
        user.refresh_from_db()

    def sign_in(self, user):
        """Present a valid token; returns the user and how often Auth0 is asked."""
        with patch.object(self.users_tasks.sync_remote_user, "delay") as sync:
            found = get_auth0_user_from_token(user.username)
        return found, sync.call_count

    def test_a_profile_without_every_field_is_still_applied(self):
        # Email and password sign-ups have no given or family name.
        user = User.objects.create_user(username="auth0|new", name="Kept")
        self.sync(user, email="new@example.com", email_verified=True)
        self.assertTrue(user.synced and user.is_active)
        self.assertEqual((user.email, user.name), ("new@example.com", "Kept"))

    def test_an_unverified_account_opens_once_the_address_is_verified(self):
        cache.clear()
        user = User.objects.create_user(username="auth0|unverified")
        self.sync(user, email="new@example.com", email_verified=False)
        self.assertFalse(user.is_active)
        # Asked once, however many requests the page sends.
        self.assertEqual(self.sign_in(user), (None, 1))
        self.assertEqual(self.sign_in(user), (None, 0))

        self.sync(user, email="new@example.com", email_verified=True)
        self.assertEqual(self.sign_in(user), (user, 0))

    def test_an_account_that_an_admin_disabled_stays_disabled(self):
        cache.clear()
        for name, synced_first in (("auth0|known", True), ("auth0|early", False)):
            with self.subTest(synced_first=synced_first):
                user = User.objects.create_user(username=name)
                if synced_first:
                    self.sync(user, email_verified=True)
                User.objects.filter(pk=user.pk).update(is_active=False)
                self.assertEqual(self.sign_in(user), (None, 0))
                self.sync(user, email_verified=True)
                self.assertFalse(user.is_active)

    def test_an_error_response_leaves_the_account_to_the_next_sync(self):
        user = User.objects.create_user(username="auth0|later")
        error = {"statusCode": 404, "error": "Not Found"}
        self.users_tasks.apply_data_to_user(error, user.username)
        user.refresh_from_db()
        self.assertFalse(user.synced)
        self.assertTrue(user.is_active)

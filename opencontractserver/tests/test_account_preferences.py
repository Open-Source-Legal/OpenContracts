"""What a signed-in user answers once stays on their account.

Each answer is saved by one request and read by another, as when the user comes
back later or in another browser.
"""

from datetime import datetime

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from config.jwt_auth.settings import jwt_settings
from config.jwt_auth.shortcuts import get_token

User = get_user_model()

PREFERENCES = (
    "{ me { cookieConsentAccepted cookieConsentDate dismissedGettingStarted } }"
)
UNANSWERED = {
    "cookieConsentAccepted": False,
    "cookieConsentDate": None,
    "dismissedGettingStarted": False,
}


class AccountPreferencesTest(TestCase):
    def setUp(self):
        self.user, self.other = (
            User.objects.create_user(username=name, password="testpass123")
            for name in ("Pat-Reader", "Sam-Reader")
        )

    def graphql(self, query: str, user=None) -> dict:
        headers = {}
        if user:
            prefix = jwt_settings.JWT_AUTH_HEADER_PREFIX
            headers["authorization"] = f"{prefix} {get_token(user)}"
        response = self.client.post(
            "/graphql/",
            {"query": query},
            content_type="application/json",
            headers=headers,
        )
        return response.json()

    def preferences(self, user) -> dict:
        answer = self.graphql(PREFERENCES, user)
        self.assertNotIn("errors", answer)
        return answer["data"]["me"]

    def test_cookie_consent_is_saved_with_its_date(self):
        self.assertEqual(self.preferences(self.user), UNANSWERED)

        before = timezone.now()
        answer = self.graphql("mutation { acceptCookieConsent { ok } }", self.user)
        self.assertEqual(answer["data"], {"acceptCookieConsent": {"ok": True}})

        saved = self.preferences(self.user)
        self.assertTrue(saved["cookieConsentAccepted"])
        self.assertFalse(saved["dismissedGettingStarted"])
        accepted_at = datetime.fromisoformat(saved["cookieConsentDate"])
        self.assertTrue(before <= accepted_at <= timezone.now())
        self.assertEqual(self.preferences(self.other), UNANSWERED)

    def test_dismissing_the_getting_started_guide_is_saved(self):
        answer = self.graphql("mutation { dismissGettingStarted { ok } }", self.user)
        self.assertEqual(answer["data"], {"dismissGettingStarted": {"ok": True}})
        self.assertEqual(
            self.preferences(self.user),
            {**UNANSWERED, "dismissedGettingStarted": True},
        )
        self.assertEqual(self.preferences(self.other), UNANSWERED)

    def test_a_visitor_without_an_account_is_refused(self):
        for mutation in ("acceptCookieConsent", "dismissGettingStarted"):
            with self.subTest(mutation=mutation):
                answer = self.graphql(f"mutation {{ {mutation} {{ ok }} }}")
                self.assertIn("errors", answer)
                self.assertIsNone(answer["data"][mutation])

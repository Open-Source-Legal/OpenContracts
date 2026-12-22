"""Local sign-in: where the admin form is served and how long tokens last."""

import importlib
from datetime import timedelta
from time import time

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import clear_url_caches, resolve, reverse
from django.utils import timezone

import config.urls
from config.admin_auth.views import Auth0AdminLoginView, Auth0AdminLogoutView
from config.jwt_auth.exceptions import JSONWebTokenExpired
from config.jwt_auth.shortcuts import get_token, get_user_by_token

User = get_user_model()


class AdminLocationTests(TestCase):
    def reload_urls(self):
        importlib.reload(config.urls)
        clear_url_caches()

    def test_a_custom_location_serves_the_same_login_form(self):
        self.addCleanup(self.reload_urls)
        with override_settings(ADMIN_URL="back-office/"):
            self.reload_urls()
            for name, view in (
                ("login", Auth0AdminLoginView),
                ("logout", Auth0AdminLogoutView),
            ):
                url = reverse(f"admin:{name}")
                self.assertEqual(url, f"/back-office/{name}/")
                self.assertIs(vars(resolve(url).func)["view_class"], view)
            response = self.client.get("/back-office/login/")
            self.assertTemplateUsed(response, "admin/auth0_login.html")


class TokenLifetimeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="member", password="first-pass")

    def issued(self, seconds_ago):
        issued_at = int(time()) - seconds_ago
        return get_token(self.user, origIat=issued_at)

    def me(self, token):
        return self.client.post(
            "/graphql/",
            {"query": "{ me { username } }"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        ).json()

    def test_a_password_change_ends_earlier_tokens(self):
        earlier = self.issued(60)
        self.assertEqual(self.me(earlier)["data"]["me"]["username"], "member")

        self.user.set_password("second-pass")
        self.user.save()
        self.assertEqual(
            self.me(earlier)["errors"], [{"message": "Signature has expired"}]
        )
        self.assertEqual(self.me(self.issued(0))["data"]["me"]["username"], "member")

    def test_withdrawing_the_password_ends_earlier_tokens(self):
        for fields in (None, ["password"]):
            with self.subTest(fields=fields):
                user = User.objects.create_user(username=f"{fields}", password="pass")
                earlier = get_token(user, origIat=int(time()) - 60)
                user.set_unusable_password()
                user.save(update_fields=fields)
                with self.assertRaises(JSONWebTokenExpired):
                    get_user_by_token(earlier)

    def test_the_change_is_recorded_whichever_fields_are_saved(self):
        self.user.set_password("second-pass")
        self.user.save(update_fields=["password"])
        self.user.refresh_from_db()
        assert self.user.password_changed_at is not None
        self.assertAlmostEqual(
            self.user.password_changed_at, timezone.now(), delta=timedelta(minutes=1)
        )

    def test_other_saves_and_new_accounts_leave_tokens_alone(self):
        earlier = self.issued(60)
        self.user.first_name = "Sam"
        self.user.save()
        self.assertTrue(self.client.login(username="member", password="first-pass"))
        self.assertIsNone(User.objects.get(pk=self.user.pk).password_changed_at)
        self.assertEqual(get_user_by_token(earlier), self.user)

    @override_settings(GRAPHQL_JWT={"JWT_ALLOW_REFRESH": False})
    def test_tokens_without_an_issue_date(self):
        # The issue date then follows from the expiry.
        earlier = get_token(self.user, exp=int(time()) + 60)
        self.user.set_password("second-pass")
        self.user.save()
        with self.assertRaises(JSONWebTokenExpired):
            get_user_by_token(earlier)
        self.assertEqual(get_user_by_token(get_token(self.user)), self.user)

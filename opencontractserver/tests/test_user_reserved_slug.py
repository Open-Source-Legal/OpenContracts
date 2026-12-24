"""Accounts whose name is also a reserved slug, such as "admin"."""

from django.contrib.auth import get_user_model
from django.test import TestCase

User = get_user_model()


class ReservedUserSlugTests(TestCase):
    def test_a_generated_slug_is_never_a_reserved_one(self):
        user = User.objects.create_user(username="api", password="x")
        self.assertEqual(user.slug, "api-2")
        user.name = "Administrator"
        user.save()  # failed: "Slug is reserved and cannot be used."
        user.refresh_from_db()
        self.assertEqual((user.name, user.slug), ("Administrator", "api-2"))

    def test_an_account_that_already_has_one_can_be_saved_and_keeps_it(self):
        user = User.objects.create_user(username="someone", password="x")
        User.objects.filter(pk=user.pk).update(slug="settings")
        user = User.objects.get(pk=user.pk)
        user.name = "Administrator"
        user.save()
        user.refresh_from_db()
        self.assertEqual((user.name, user.slug), ("Administrator", "settings"))

    def test_nobody_can_choose_one(self):
        user = User.objects.create_user(username="someone", password="x")
        user.slug = "login"
        with self.assertRaisesMessage(ValueError, "reserved"):
            user.save()
        with self.assertRaisesMessage(ValueError, "reserved"):
            User(username="new", slug="graphql").save()

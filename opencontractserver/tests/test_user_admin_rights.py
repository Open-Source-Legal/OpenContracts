"""What staff who manage accounts can do in the admin site, through real requests."""

from typing import Any, ClassVar

from django.contrib.auth.models import Group, Permission
from django.test import TestCase
from django.urls import reverse
from rest_framework.authtoken.models import Token

from opencontractserver.users.admin import UserAdmin
from opencontractserver.users.models import User

RIGHTS = ("is_superuser", "groups", "user_permissions")


class UserAdminRightsTests(TestCase):
    helpdesk: ClassVar[User]
    root: ClassVar[User]
    person: ClassVar[User]

    @classmethod
    def setUpTestData(cls):
        cls.helpdesk = cls.staff(
            "helpdesk", "view_user", "change_user", "delete_user", "add_user"
        )
        cls.root = User.objects.create_superuser(username="root", password="old-secret")
        cls.person = User.objects.create_user(username="person", password="old-secret")

    @staticmethod
    def staff(name, *codenames):
        user = User.objects.create_user(username=name, password="x", is_staff=True)
        user.user_permissions.set(Permission.objects.filter(codename__in=codenames))
        return user

    def setUp(self):
        self.client.force_login(self.helpdesk)

    def change(self, account, **changes):
        """Send the form of the account as a browser would, with these changes."""
        url = reverse("admin:users_user_change", args=[account.pk])
        data = {
            "username": account.username,
            "name": account.name,
            "email": account.email,
            "is_active": "on",
            "date_joined_0": account.date_joined.strftime("%Y-%m-%d"),
            "date_joined_1": account.date_joined.strftime("%H:%M:%S"),
            **changes,
        }
        response = self.client.post(url, data)
        if response.status_code == 200:
            self.fail(response.context["adminform"].form.errors)
        account.refresh_from_db()
        return response.status_code

    def set_password(self, account):
        url = reverse("admin:auth_user_password_change", args=[account.pk])
        new = {"password1": "Quite-new-91", "password2": "Quite-new-91"}
        status = self.client.post(url, new).status_code
        account.refresh_from_db()
        return status, account.check_password(new["password1"])

    def delete(self, account):
        url = reverse("admin:users_user_delete", args=[account.pk])
        status = self.client.post(url, {"post": "yes"}).status_code
        return status, not User.objects.filter(pk=account.pk).exists()

    def delete_page(self, account):
        """It opens for whoever may delete the account itself. To confirm also takes the
        rights to delete what goes with it, which is up to Django."""
        url = reverse("admin:users_user_delete", args=[account.pk])
        return self.client.get(url).status_code

    def test_nobody_gives_themselves_more_rights(self):
        group = Group.objects.create(name="Partners")
        everything = Permission.objects.values_list("pk", flat=True)
        before = set(self.helpdesk.user_permissions.all())
        groups = set(self.helpdesk.groups.all())
        status = self.change(
            self.helpdesk,
            is_staff="on",
            is_superuser="on",
            groups=[group.pk],
            user_permissions=list(everything),
            name="Help Desk",
        )
        self.assertEqual(status, 302)
        self.assertEqual(self.helpdesk.name, "Help Desk")  # The form was accepted.
        self.assertFalse(self.helpdesk.is_superuser)
        self.assertEqual(set(self.helpdesk.user_permissions.all()), before)
        self.assertEqual(set(self.helpdesk.groups.all()), groups)

    def test_nobody_gives_somebody_else_more_rights(self):
        self.assertEqual(self.change(self.person, is_superuser="on"), 302)
        self.assertFalse(self.person.is_superuser)

    def test_a_superuser_is_out_of_reach(self):
        self.assertEqual(self.change(self.root, email="mine@example.com"), 403)
        self.assertNotEqual(self.root.email, "mine@example.com")
        self.assertEqual(self.set_password(self.root), (403, False))
        self.assertEqual(self.delete_page(self.root), 403)

    def test_a_superuser_survives_the_deletion_of_a_selection(self):
        # With these, Django lets them delete everything that goes with an account.
        everything = Permission.objects.filter(codename__startswith="delete_")
        self.helpdesk.user_permissions.add(*everything)
        self.assertEqual(self.delete(self.root), (403, False))
        self.client.post(
            reverse("admin:users_user_changelist"),
            {
                "action": "delete_selected",
                "_selected_action": [self.root.pk, self.person.pk],
                "post": "yes",
            },
        )
        accounts = User.objects.filter(pk__in=[self.root.pk, self.person.pk])
        self.assertEqual(accounts.count(), 2)
        self.assertEqual(self.delete(self.person), (302, True))

    def test_so_is_an_account_with_a_permission_that_they_lack(self):
        by_themselves = self.staff("records", "delete_corpus")
        by_group = self.staff("auditor")
        auditors = Group.objects.create(name="Auditors")
        auditors.permissions.set(Permission.objects.filter(codename="view_auditevent"))
        by_group.groups.add(auditors)
        for account in (by_themselves, by_group):
            for active in (True, False):
                with self.subTest(account.username, active=active):
                    User.objects.filter(pk=account.pk).update(is_active=active)
                    self.assertEqual(self.set_password(account), (403, False))
                    self.assertEqual(self.change(account), 403)
                    self.assertEqual(self.delete_page(account), 403)

    def test_a_deactivated_superuser_too(self):
        User.objects.filter(pk=self.root.pk).update(is_active=False)
        self.assertEqual(self.set_password(self.root), (403, False))
        self.assertEqual(self.change(self.root), 403)

    def test_ordinary_accounts_are_managed_as_before(self):
        colleague = self.staff("colleague", "view_user")
        for account in (self.person, colleague, self.helpdesk):
            with self.subTest(account.username):
                self.assertEqual(self.change(account, name="New", is_staff="on"), 302)
                self.assertEqual(account.name, "New")
                self.assertEqual(self.set_password(account), (302, True))
                self.client.force_login(self.helpdesk)
                self.assertEqual(self.delete_page(account), 200)

    def test_superusers_hand_out_rights(self):
        self.client.force_login(self.root)
        group = Group.objects.create(name="Partners")
        page = self.client.get(
            reverse("admin:users_user_change", args=[self.person.pk])
        )
        form = page.context["adminform"].form
        self.assertLessEqual(set(RIGHTS), set(form.fields))
        self.assertEqual(
            self.change(self.person, is_superuser="on", groups=[group.pk]), 302
        )
        self.assertTrue(self.person.is_superuser)
        self.assertEqual(list(self.person.groups.all()), [group])
        self.assertEqual(self.set_password(self.person), (302, True))
        self.assertEqual(self.delete(self.person), (302, True))

    def test_the_form_shows_rights_without_fields_for_them(self):
        page = self.client.get(
            reverse("admin:users_user_change", args=[self.person.pk])
        )
        self.assertContains(page, "Superuser status")
        self.assertFalse(set(RIGHTS) & set(page.context["adminform"].form.fields))
        self.assertEqual(UserAdmin.only_superusers_change, RIGHTS)

    def test_the_box_that_activates_an_account_says_so(self):
        page = self.client.get(
            reverse("admin:users_user_change", args=[self.person.pk])
        )
        box = page.context["adminform"].form["is_active"]
        self.assertEqual((box.label, box.value()), ("Active", True))

    def test_groups_and_api_tokens_are_for_superusers(self):
        """No permission opens these pages to other staff."""
        named = ("group", "tokenproxy", "token")
        self.helpdesk.user_permissions.add(
            *Permission.objects.filter(content_type__model__in=named)
        )
        group = Group.objects.create(name="Partners")
        self.helpdesk.groups.add(group)
        key = Token.objects.create(user=self.person).key
        pages: dict[str, tuple[int, dict[str, Any]]] = {
            "auth_group": (group.pk, {"name": "Renamed"}),
            "authtoken_tokenproxy": (self.person.pk, {"user": self.root.pk}),
        }
        for user, status in ((self.helpdesk, 403), (self.root, 200)):
            self.client.force_login(user)
            index = self.client.get(reverse("admin:index"))
            for page, (pk, _) in pages.items():
                with self.subTest(page, user=user.username):
                    for view, *args in (
                        ("changelist",),
                        ("add",),
                        ("change", pk),
                        ("delete", pk),
                    ):
                        url = reverse(f"admin:{page}_{view}", args=args)
                        self.assertEqual(self.client.get(url).status_code, status, view)
                    listed = reverse(f"admin:{page}_changelist")
                    self.assertEqual(listed in index.content.decode(), status == 200)

        self.client.force_login(self.helpdesk)
        for page, (pk, form) in pages.items():
            for view, *args in (("add",), ("change", pk), ("delete", pk)):
                url = reverse(f"admin:{page}_{view}", args=args)
                response = self.client.post(url, {**form, "post": "yes"})
                self.assertEqual(response.status_code, 403, url)
        self.assertEqual(Group.objects.get(pk=group.pk).name, "Partners")
        self.assertEqual(Token.objects.get().key, key)

    def test_superusers_manage_groups_and_api_tokens_as_before(self):
        self.client.force_login(self.root)
        self.client.post(reverse("admin:auth_group_add"), {"name": "Partners"})
        self.assertTrue(Group.objects.filter(name="Partners").exists())
        self.client.post(
            reverse("admin:authtoken_tokenproxy_add"), {"user": self.person.pk}
        )
        self.assertEqual(Token.objects.get().user, self.person)

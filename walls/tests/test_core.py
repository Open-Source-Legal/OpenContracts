"""ObjectPermissionChecker, the authentication backend and model plumbing."""

from django.contrib.auth.models import AnonymousUser, Permission
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.test import override_settings

from walls import registry
from walls.backends import ObjectPermissionBackend
from walls.core import ObjectPermissionChecker
from walls.exceptions import WrongAppError
from walls.models import (
    GroupObjectPermissionBase,
    UserObjectPermission,
    UserObjectPermissionBase,
)
from walls.shortcuts import assign_perm, remove_perm
from walls.testapp.models import Matter, MatterUserGrant, Note
from walls.tests.base import WallsTestCase, make_user, permission
from walls.utils import evict_obj_perms_cache, get_anonymous_user


class CheckerTests(WallsTestCase):
    def setUp(self):
        super().setUp()
        assign_perm("change_matter", self.partner, self.acme)
        assign_perm("view_matter", self.team, self.acme)

    def test_one_query_for_grants_then_cached(self):
        checker = ObjectPermissionChecker(self.partner)
        ContentType.objects.get_for_model(Matter)
        with self.assertNumQueries(2):  # grants (user + groups), then walls
            self.assertTrue(checker.has_perm("change_matter", self.acme))
        with self.assertNumQueries(0):
            self.assertTrue(checker.has_perm("walls_testapp.view_matter", self.acme))
            self.assertFalse(checker.has_perm("delete_matter", self.acme))
        with override_settings(WALLS_ENFORCE_WALLS=False):
            with self.assertNumQueries(1):
                ObjectPermissionChecker(self.partner).get_perms(self.acme)

    def test_objects_without_grants_cost_no_wall_query(self):
        checker = ObjectPermissionChecker(self.outsider)
        ContentType.objects.get_for_model(Matter)
        with self.assertNumQueries(1):
            self.assertEqual(checker.get_perms(self.acme), [])

    def test_a_checker_does_not_notice_later_grants(self):
        checker = ObjectPermissionChecker(self.outsider)
        self.assertFalse(checker.has_perm("view_matter", self.acme))
        assign_perm("view_matter", self.outsider, self.acme)
        self.assertFalse(checker.has_perm("view_matter", self.acme))
        self.assertTrue(
            ObjectPermissionChecker(self.outsider).has_perm("view_matter", self.acme)
        )

    def test_group_checker(self):
        checker = ObjectPermissionChecker(self.team)
        self.assertEqual(checker.get_perms(self.acme), ["view_matter"])
        self.assertEqual(list(checker.get_user_perms(self.acme)), [])
        self.assertEqual(checker.get_local_cache_key(self.acme)[1], str(self.acme.pk))

    def test_inactive_user_and_superuser(self):
        self.partner.is_active = False
        checker = ObjectPermissionChecker(self.partner)
        self.assertFalse(checker.has_perm("change_matter", self.acme))
        self.assertEqual(list(checker.get_group_perms(self.acme)), [])
        self.assertEqual(checker.prefetch_perms([self.acme]), [])

        boss = ObjectPermissionChecker(make_user("boss", is_superuser=True))
        self.assertTrue(boss.has_perm("anything_at_all", self.acme))
        self.assertEqual(len(boss.get_perms(self.acme)), 5)
        self.assertTrue(boss.prefetch_perms(Matter.objects.all()))
        with self.assertNumQueries(0):
            self.assertTrue(boss.has_perm("delete_matter", self.merger))

    def test_prefetch_direct_and_generic(self):
        assign_perm("view_note", self.partner, self.acme_note)
        assign_perm("change_note", self.team, self.acme_note)
        checker = ObjectPermissionChecker(self.partner)
        self.assertTrue(checker.prefetch_perms(Matter.objects.all()))
        self.assertTrue(checker.prefetch_perms(list(Note.objects.all())))
        self.assertTrue(checker.prefetch_perms([]))
        with self.assertNumQueries(0):
            self.assertEqual(
                sorted(checker.get_perms(self.acme)), ["change_matter", "view_matter"]
            )
            self.assertEqual(checker.get_perms(self.merger), [])
            self.assertEqual(
                sorted(checker.get_perms(self.acme_note)), ["change_note", "view_note"]
            )
            self.assertEqual(checker.get_perms(self.merger_note), [])

        group_checker = ObjectPermissionChecker(self.team)
        group_checker.prefetch_perms(Matter.objects.all())
        with self.assertNumQueries(0):
            self.assertEqual(group_checker.get_perms(self.acme), ["view_matter"])

    @override_settings(WALLS_AUTO_PREFETCH=True, WALLS_ENFORCE_WALLS=False)
    def test_auto_prefetch_loads_one_model_at_a_time(self):
        assign_perm("view_note", self.partner, self.acme_note)
        user = type(self.partner).objects.get(pk=self.partner.pk)
        ContentType.objects.get_for_model(Matter)
        ContentType.objects.get_for_model(Note)
        checker = ObjectPermissionChecker(user)
        with self.assertNumQueries(2):  # user and group grants on matters only
            self.assertTrue(checker.has_perm("change_matter", self.acme))
        with self.assertNumQueries(0):
            self.assertFalse(checker.has_perm("change_matter", self.merger))
            # A second checker for the same user object reuses the store.
            self.assertTrue(
                ObjectPermissionChecker(user).has_perm("view_matter", self.acme)
            )
        with self.assertNumQueries(2):
            self.assertTrue(checker.has_perm("view_note", self.acme_note))

        # The store is a snapshot until it is evicted.
        remove_perm("change_matter", user, self.acme)
        self.assertTrue(
            ObjectPermissionChecker(user).has_perm("change_matter", self.acme)
        )
        self.assertTrue(evict_obj_perms_cache(user))
        self.assertFalse(evict_obj_perms_cache(user))
        self.assertFalse(
            ObjectPermissionChecker(user).has_perm("change_matter", self.acme)
        )
        self.assertTrue(user.evict_obj_perms_cache())

    @override_settings(WALLS_AUTO_PREFETCH=True)
    def test_auto_prefetch_for_groups(self):
        checker = ObjectPermissionChecker(self.team)
        self.assertEqual(checker.get_perms(self.acme), ["view_matter"])
        self.assertEqual(checker.get_perms(self.merger), [])


class BackendTests(WallsTestCase):
    def setUp(self):
        super().setUp()
        self.backend = ObjectPermissionBackend()
        assign_perm("change_matter", self.partner, self.acme)
        assign_perm("view_matter", self.team, self.acme)

    def test_object_checks_through_django(self):
        self.assertTrue(self.partner.has_perm("walls_testapp.change_matter", self.acme))
        self.assertTrue(self.partner.has_perm("view_matter", self.acme))
        self.assertFalse(
            self.partner.has_perm("walls_testapp.change_matter", self.merger)
        )
        self.assertFalse(self.partner.has_perm("walls_testapp.change_matter"))
        self.assertEqual(
            self.partner.get_all_permissions(self.acme),
            {"change_matter", "view_matter"},
        )
        self.assertEqual(self.partner.get_group_permissions(self.acme), {"view_matter"})

    def test_backend_contract(self):
        self.assertIsNone(self.backend.authenticate(None, username="x", password="y"))
        self.assertFalse(self.backend.has_perm(self.partner, "change_matter", None))
        self.assertFalse(self.backend.has_perm(self.partner, "change_matter", "text"))
        self.assertEqual(self.backend.get_all_permissions(self.partner, None), set())
        self.assertEqual(self.backend.get_group_permissions(self.partner, None), set())
        with self.assertRaises(WrongAppError):
            self.backend.has_perm(self.partner, "auth.change_matter", self.acme)

    def test_anonymous_visitors_use_the_anonymous_user_row(self):
        visitor = AnonymousUser()
        self.assertFalse(self.backend.has_perm(visitor, "view_matter", self.acme))
        assign_perm("view_matter", get_anonymous_user(), self.acme)
        self.assertTrue(self.backend.has_perm(visitor, "view_matter", self.acme))
        self.assertEqual(
            self.backend.get_all_permissions(visitor, self.acme), {"view_matter"}
        )
        with override_settings(ANONYMOUS_USER_NAME=None):
            self.assertFalse(self.backend.has_perm(visitor, "view_matter", self.acme))
            self.assertEqual(
                self.backend.get_all_permissions(visitor, self.acme), set()
            )


class ModelTests(WallsTestCase):
    def test_bases_match_the_guardian_schema(self):
        """Swapping the base class of a direct model must not change its table."""
        user_fields = {f.name for f in UserObjectPermissionBase._meta.get_fields()}
        group_fields = {f.name for f in GroupObjectPermissionBase._meta.get_fields()}
        self.assertEqual(user_fields, {"permission", "user"})
        self.assertEqual(group_fields, {"permission", "group"})
        self.assertEqual(
            MatterUserGrant._meta.unique_together,
            (("user", "permission", "content_object"),),
        )
        self.assertEqual(
            UserObjectPermission._meta.unique_together,
            (("user", "permission", "object_pk"),),
        )
        self.assertTrue(UserObjectPermissionBase._meta.abstract)

    def test_rows_validate_their_permission_and_describe_themselves(self):
        row = assign_perm("change_matter", self.associate, self.acme)
        self.assertEqual(str(row), f"{self.acme} | {self.associate} | change_matter")
        bad = MatterUserGrant(
            user=self.associate,
            content_object=self.acme,
            permission=permission("change_note"),
        )
        with self.assertRaises(ValidationError):
            bad.save()

    def test_managers_know_their_shape(self):
        self.assertEqual(MatterUserGrant.objects.user_or_group_field, "user")
        self.assertFalse(MatterUserGrant.objects.is_generic())
        self.assertTrue(UserObjectPermission.objects.is_generic())
        with self.assertWarns(DeprecationWarning):
            MatterUserGrant.objects.assign("view_matter", self.associate, self.acme)

    def test_receivers_and_custom_content_types_use_the_orm_path(self):
        """Signals on a permission model must keep firing."""
        from django.db.models.signals import post_save

        seen = []

        def receiver(sender, instance, created, **kwargs):
            seen.append((instance.permission.codename, created))

        post_save.connect(receiver, sender=MatterUserGrant)
        try:
            assign_perm("change_matter", self.associate, self.acme)
            assign_perm("change_matter", self.associate, self.acme)
        finally:
            post_save.disconnect(receiver, sender=MatterUserGrant)
        self.assertEqual(seen, [("change_matter", True)])
        self.assertEqual(MatterUserGrant.objects.count(), 1)

    def test_permission_cache_follows_permission_changes(self):
        ctype = ContentType.objects.get_for_model(Matter)
        self.assertIsNone(registry.permission_id(ctype, "sign_matter"))
        created = Permission.objects.create(
            content_type=ctype, codename="sign_matter", name="Can sign"
        )
        self.assertEqual(registry.permission_id(ctype, "sign_matter"), created.pk)
        with self.assertNumQueries(0):
            registry.permission_id(ctype, "view_matter")
        created.delete()
        self.assertIsNone(registry.permission_id(ctype, "sign_matter"))

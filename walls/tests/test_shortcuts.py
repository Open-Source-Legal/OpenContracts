"""The guardian-compatible shortcut API against every storage variant."""

from django.contrib.auth.models import AnonymousUser, Group, Permission
from django.core.exceptions import ValidationError
from django.test import override_settings

from walls.exceptions import (
    MixedContentTypeError,
    MultipleIdentityAndObjectError,
    NotUserNorGroup,
    ObjectNotPersisted,
    WrongAppError,
)
from walls.models import GroupObjectPermission, UserObjectPermission
from walls.shortcuts import (
    assign_perm,
    assign_perms,
    get_group_perms,
    get_groups_with_perms,
    get_objects_for_group,
    get_objects_for_user,
    get_perms,
    get_perms_for_model,
    get_user_perms,
    get_users_with_perms,
    remove_perm,
    remove_perms,
    set_perms,
)
from walls.testapp.models import (
    Artifact,
    Matter,
    MatterGroupGrant,
    MatterUserGrant,
    Memo,
    Note,
    Tag,
)
from walls.tests.base import WallsTestCase, make_group, make_user, permission
from walls.utils import (
    get_anonymous_user,
    get_group_obj_perms_model,
    get_user_obj_perms_model,
)


class StorageSelectionTests(WallsTestCase):
    def test_direct_tables_win_over_generic_ones(self):
        self.assertIs(get_user_obj_perms_model(self.acme), MatterUserGrant)
        self.assertIs(get_group_obj_perms_model(Matter), MatterGroupGrant)

    def test_models_without_direct_tables_use_generic_ones(self):
        self.assertIs(get_user_obj_perms_model(self.acme_note), UserObjectPermission)
        self.assertIs(get_group_obj_perms_model(self.tag), GroupObjectPermission)
        self.assertIs(get_user_obj_perms_model(), UserObjectPermission)

    def test_a_disabled_direct_table_falls_back_to_generic(self):
        memo = Memo.objects.create(title="Draft")
        self.assertIs(get_user_obj_perms_model(memo), UserObjectPermission)
        assign_perm("change_memo", self.associate, memo)
        self.assertEqual(get_perms(self.associate, memo), ["change_memo"])
        self.assertEqual(UserObjectPermission.objects.count(), 1)


class AssignAndRemoveTests(WallsTestCase):
    def test_grant_and_revoke_on_direct_table(self):
        row = assign_perm("walls_testapp.change_matter", self.associate, self.acme)
        self.assertIsNotNone(row.pk)
        self.assertEqual(row.content_object, self.acme)
        self.assertTrue(
            self.associate.has_perm("walls_testapp.change_matter", self.acme)
        )
        self.assertFalse(
            self.associate.has_perm("walls_testapp.change_matter", self.merger)
        )

        deleted, _ = remove_perm("change_matter", self.associate, self.acme)
        self.assertEqual(deleted, 1)
        self.assertEqual(get_perms(self.associate, self.acme), [])

    def test_grant_on_generic_tables_for_uuid_and_text_keys(self):
        assign_perm("change_note", self.associate, self.acme_note)
        assign_perm("delete_tag", self.team, self.tag)
        row = UserObjectPermission.objects.get()
        self.assertEqual(row.object_pk, str(self.acme_note.pk))
        self.assertEqual(row.content_object, self.acme_note)
        self.assertEqual(get_perms(self.associate, self.acme_note), ["change_note"])
        self.assertEqual(get_perms(self.partner, self.tag), ["delete_tag"])
        self.assertEqual(get_perms(self.outsider, self.tag), [])

    def test_granting_twice_keeps_one_row_and_returns_it(self):
        first = assign_perm("change_matter", self.associate, self.acme)
        second = assign_perm("change_matter", self.associate, self.acme)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(MatterUserGrant.objects.count(), 1)

    def test_a_single_grant_is_a_single_statement(self):
        assign_perm("change_matter", self.associate, self.acme)  # warm caches
        with self.assertNumQueries(1):
            assign_perm("view_matter", self.associate, self.acme)
        with self.assertNumQueries(1):
            remove_perm("view_matter", self.associate, self.acme)

    def test_permission_instances_and_wrong_content_types(self):
        change_matter = permission("change_matter")
        assign_perm(change_matter, self.associate, self.acme)
        self.assertEqual(get_perms(self.associate, self.acme), ["change_matter"])
        remove_perm(change_matter, self.associate, self.acme)
        self.assertEqual(get_perms(self.associate, self.acme), [])

        with self.assertRaises(ValidationError):
            assign_perm(change_matter, self.associate, self.acme_artifact)
        with self.assertRaises(Permission.DoesNotExist):
            assign_perm("no_such_permission", self.associate, self.acme)

    def test_unsaved_objects_and_strange_identities_are_rejected(self):
        with self.assertRaises(ObjectNotPersisted):
            assign_perm("change_matter", self.associate, Matter(name="unsaved"))
        with self.assertRaises(ObjectNotPersisted):
            remove_perm("change_matter", self.associate, Matter(name="unsaved"))
        with self.assertRaises(NotUserNorGroup):
            assign_perm("change_matter", "nobody", self.acme)

    def test_removing_an_unknown_permission_is_a_noop(self):
        self.assertEqual(
            remove_perm("no_such_perm", self.associate, self.acme), (0, {})
        )

    def test_bulk_over_objects(self):
        matters = Matter.objects.all()
        created = assign_perm("view_matter", self.associate, matters)
        self.assertEqual(len(created), 2)
        # Only the missing grants are created the second time.
        extra = Matter.objects.create(name="Third")
        created = assign_perm("view_matter", self.associate, [self.acme, extra])
        self.assertEqual([row.content_object for row in created], [extra])
        self.assertEqual(
            set(get_objects_for_user(self.associate, "walls_testapp.view_matter")),
            {self.acme, self.merger, extra},
        )

        remove_perm("view_matter", self.associate, Matter.objects.filter(pk=extra.pk))
        remove_perm("view_matter", self.associate, [self.acme])
        self.assertEqual(
            set(get_objects_for_user(self.associate, "walls_testapp.view_matter")),
            {self.merger},
        )
        self.assertIsNone(assign_perm("view_matter", self.associate, []))
        self.assertIsNone(remove_perm("view_matter", self.associate, []))

    def test_bulk_over_generic_objects(self):
        notes = Note.objects.all()
        assign_perm("view_note", self.team, notes)
        self.assertEqual(GroupObjectPermission.objects.count(), 2)
        self.assertEqual(
            set(get_objects_for_user(self.partner, "walls_testapp.view_note")),
            set(notes),
        )
        remove_perm("view_note", self.team, notes)
        self.assertEqual(GroupObjectPermission.objects.count(), 0)

    def test_bulk_over_principals(self):
        users = [self.associate, self.outsider]
        assign_perm("view_matter", users, self.acme)
        assign_perm("view_matter", users, self.acme)  # conflicts are ignored
        self.assertEqual(MatterUserGrant.objects.count(), 2)
        other = make_group()
        assign_perm(
            "view_matter",
            Group.objects.filter(pk__in=[self.team.pk, other.pk]),
            self.acme,
        )
        self.assertEqual(MatterGroupGrant.objects.count(), 2)

        remove_perm("view_matter", users, self.acme)
        remove_perm("view_matter", Group.objects.filter(pk=other.pk), self.acme)
        self.assertEqual(MatterUserGrant.objects.count(), 0)
        self.assertEqual(
            list(MatterGroupGrant.objects.values_list("group", flat=True)),
            [self.team.pk],
        )
        self.assertIsNone(assign_perm("view_matter", [], self.acme))

    def test_bulk_on_both_sides_is_refused(self):
        with self.assertRaises(MultipleIdentityAndObjectError):
            assign_perm("view_matter", [self.associate], [self.acme])
        with self.assertRaises(MultipleIdentityAndObjectError):
            remove_perm("view_matter", [self.associate], [self.acme])
        with self.assertRaises(MultipleIdentityAndObjectError):
            remove_perm("walls_testapp.view_matter", [self.associate])

    def test_global_permissions(self):
        permission = assign_perm("walls_testapp.change_matter", self.associate)
        self.assertEqual(permission.codename, "change_matter")
        self.assertTrue(
            self.associate.user_permissions.filter(codename="change_matter").exists()
        )
        assign_perm("walls_testapp.change_matter", self.team)
        self.assertTrue(self.team.permissions.filter(codename="change_matter").exists())
        remove_perm("walls_testapp.change_matter", self.associate)
        remove_perm("walls_testapp.change_matter", self.team)
        self.assertFalse(self.associate.user_permissions.exists())
        self.assertFalse(self.team.permissions.exists())
        with self.assertRaises(ValueError):
            assign_perm("change_matter", self.associate)

    def test_several_permissions_in_one_statement(self):
        get_perms(self.associate, self.acme)  # warm content type cache
        with self.assertNumQueries(2):  # permission ids, then one upsert
            rows = assign_perms(
                ["view_matter", "change_matter", "review_matter"],
                self.associate,
                self.acme,
            )
        self.assertEqual(len(rows), 3)
        self.assertEqual(
            sorted(get_perms(self.associate, self.acme)),
            ["change_matter", "review_matter", "view_matter"],
        )
        with self.assertNumQueries(1):
            remove_perms(["view_matter", "review_matter"], self.associate, self.acme)
        self.assertEqual(get_perms(self.associate, self.acme), ["change_matter"])

    def test_set_perms_replaces_the_whole_set(self):
        assign_perms(["view_matter", "change_matter"], self.associate, self.acme)
        assign_perm("view_matter", self.associate, self.merger)
        set_perms(["change_matter", "delete_matter"], self.associate, self.acme)
        self.assertEqual(
            sorted(get_perms(self.associate, self.acme)),
            ["change_matter", "delete_matter"],
        )
        set_perms([], self.associate, self.acme)
        self.assertEqual(get_perms(self.associate, self.acme), [])
        # Other objects are untouched.
        self.assertEqual(get_perms(self.associate, self.merger), ["view_matter"])

    def test_set_perms_on_generic_table_only_touches_that_model(self):
        """Two models can share a key value in the generic table."""
        memo = Memo.objects.create(title="Draft")
        tag = Tag.objects.create(slug=str(memo.pk))
        assign_perm("change_memo", self.associate, memo)
        assign_perm("change_tag", self.associate, tag)
        set_perms(["view_tag"], self.associate, tag)
        self.assertEqual(get_perms(self.associate, tag), ["view_tag"])
        self.assertEqual(get_perms(self.associate, memo), ["change_memo"])

    def test_user_and_group_helper_methods(self):
        self.associate.add_obj_perm("change_matter", self.acme)
        self.team.add_obj_perm("view_matter", self.acme)
        self.assertEqual(get_perms(self.associate, self.acme), ["change_matter"])
        self.assertEqual(get_perms(self.team, self.acme), ["view_matter"])
        self.associate.del_obj_perm("change_matter", self.acme)
        self.team.del_obj_perm("view_matter", self.acme)
        self.assertEqual(get_perms(self.associate, self.acme), [])
        self.assertEqual(type(self.associate).get_anonymous(), get_anonymous_user())


class ReadTests(WallsTestCase):
    def test_user_group_and_combined_perms(self):
        assign_perm("change_matter", self.partner, self.acme)
        assign_perm("view_matter", self.team, self.acme)
        self.assertEqual(
            list(get_user_perms(self.partner, self.acme)), ["change_matter"]
        )
        self.assertEqual(
            list(get_group_perms(self.partner, self.acme)), ["view_matter"]
        )
        self.assertEqual(list(get_group_perms(self.team, self.acme)), ["view_matter"])
        self.assertEqual(
            sorted(get_perms(self.partner, self.acme)), ["change_matter", "view_matter"]
        )

    def test_inactive_users_hold_nothing(self):
        assign_perm("change_matter", self.associate, self.acme)
        self.associate.is_active = False
        self.assertEqual(get_perms(self.associate, self.acme), [])
        self.assertEqual(list(get_user_perms(self.associate, self.acme)), [])
        self.assertFalse(
            self.associate.has_perm("walls_testapp.change_matter", self.acme)
        )

    def test_perms_for_model(self):
        codenames = set(get_perms_for_model(Matter).values_list("codename", flat=True))
        self.assertEqual(
            codenames,
            {
                "add_matter",
                "change_matter",
                "delete_matter",
                "view_matter",
                "review_matter",
            },
        )
        self.assertEqual(
            set(get_perms_for_model("walls_testapp.Matter")),
            set(get_perms_for_model(self.acme)),
        )

    def test_users_with_perms(self):
        assign_perm("change_matter", self.associate, self.acme)
        assign_perm("view_matter", self.team, self.acme)
        boss = make_user("boss", is_superuser=True)

        self.assertEqual(
            set(get_users_with_perms(self.acme)), {self.associate, self.partner}
        )
        self.assertEqual(
            set(get_users_with_perms(self.acme, with_group_users=False)),
            {self.associate},
        )
        # A host project may ship superusers of its own.
        with_bosses = set(get_users_with_perms(self.acme, with_superusers=True))
        self.assertLessEqual({self.associate, self.partner, boss}, with_bosses)
        self.assertTrue(
            all(u.is_superuser for u in with_bosses - {self.associate, self.partner})
        )
        self.assertEqual(
            set(get_users_with_perms(self.acme, only_with_perms_in=["view_matter"])),
            {self.partner},
        )
        self.assertEqual(set(get_users_with_perms(self.merger)), set())

    def test_users_with_perms_attached_uses_a_fixed_number_of_queries(self):
        assign_perm("change_matter", self.associate, self.acme)
        assign_perm("view_matter", self.team, self.acme)
        for _ in range(5):
            assign_perm("view_matter", make_user(), self.acme)
        get_perms(self.associate, self.acme)  # warm caches

        with override_settings(WALLS_ENFORCE_WALLS=False):
            with self.assertNumQueries(4):  # users, direct, memberships, group rows
                attached = get_users_with_perms(self.acme, attach_perms=True)
        self.assertEqual(len(attached), 7)
        self.assertEqual(attached[self.associate], ["change_matter"])
        self.assertEqual(attached[self.partner], ["view_matter"])

        direct = get_users_with_perms(
            self.acme, attach_perms=True, with_group_users=False
        )
        self.assertNotIn(self.partner, direct)
        self.assertEqual(direct[self.associate], ["change_matter"])

    def test_users_with_perms_attached_superusers_and_inactive(self):
        boss = make_user("boss", is_superuser=True)
        asleep = make_user("asleep", is_active=False)
        assign_perm("change_matter", asleep, self.acme)
        attached = get_users_with_perms(
            self.acme, attach_perms=True, with_superusers=True
        )
        self.assertEqual(
            attached[boss],
            [
                "add_matter",
                "change_matter",
                "delete_matter",
                "review_matter",
                "view_matter",
            ],
        )
        self.assertEqual(attached[asleep], [])

    def test_groups_with_perms(self):
        other = make_group()
        assign_perm("view_matter", self.team, self.acme)
        assign_perm("change_matter", self.team, self.acme)
        assign_perm("delete_matter", other, self.acme)
        self.assertEqual(set(get_groups_with_perms(self.acme)), {self.team, other})
        self.assertEqual(
            set(get_groups_with_perms(self.acme, only_with_perms_in=["delete_matter"])),
            {other},
        )
        with self.assertNumQueries(1):
            attached = get_groups_with_perms(self.acme, attach_perms=True)
        self.assertEqual(
            attached,
            {self.team: ["view_matter", "change_matter"], other: ["delete_matter"]},
        )
        # ``only_with_perms_in`` selects the groups; all their perms are attached.
        self.assertEqual(
            get_groups_with_perms(
                self.acme, attach_perms=True, only_with_perms_in=["view_matter"]
            ),
            {self.team: ["view_matter", "change_matter"]},
        )


class ObjectsForUserTests(WallsTestCase):
    def test_single_permission_through_user_or_group(self):
        assign_perm("view_matter", self.partner, self.acme)
        assign_perm("view_matter", self.team, self.merger)
        found = get_objects_for_user(self.partner, "walls_testapp.view_matter")
        self.assertEqual(set(found), {self.acme, self.merger})
        self.assertEqual(
            set(
                get_objects_for_user(
                    self.partner, "walls_testapp.view_matter", use_groups=False
                )
            ),
            {self.acme},
        )
        self.assertEqual(
            list(get_objects_for_user(self.outsider, "walls_testapp.view_matter")), []
        )

    def test_all_permissions_may_be_split_between_user_and_group(self):
        assign_perm("view_matter", self.partner, self.acme)
        assign_perm("change_matter", self.team, self.acme)
        assign_perm("view_matter", self.partner, self.merger)
        perms = ["view_matter", "change_matter"]
        self.assertEqual(
            list(get_objects_for_user(self.partner, perms, Matter)), [self.acme]
        )
        self.assertEqual(
            set(get_objects_for_user(self.partner, perms, Matter, any_perm=True)),
            {self.acme, self.merger},
        )
        self.assertEqual(
            list(get_objects_for_user(self.partner, perms, Matter, use_groups=False)),
            [],
        )

    def test_the_whole_rule_is_one_query(self):
        assign_perm("view_matter", self.partner, self.acme)
        assign_perm("change_matter", self.team, self.acme)
        get_perms(self.partner, self.acme)  # warm caches
        with self.assertNumQueries(3):  # two model-level checks, then the rule
            list(
                get_objects_for_user(
                    self.partner, ["view_matter", "change_matter"], Matter
                )
            )
        with self.assertNumQueries(1):
            list(
                get_objects_for_user(
                    self.partner,
                    ["view_matter", "change_matter"],
                    Matter,
                    accept_global_perms=False,
                )
            )

    def test_generic_tables_with_uuid_text_and_integer_keys(self):
        memo = Memo.objects.create(title="Draft")
        assign_perm("view_note", self.associate, self.acme_note)
        assign_perm("view_tag", self.associate, self.tag)
        assign_perm("view_memo", self.associate, memo)
        Memo.objects.create(title="Other")
        self.assertEqual(
            list(get_objects_for_user(self.associate, "walls_testapp.view_note")),
            [self.acme_note],
        )
        self.assertEqual(
            list(get_objects_for_user(self.associate, "walls_testapp.view_tag")),
            [self.tag],
        )
        self.assertEqual(
            list(get_objects_for_user(self.associate, "walls_testapp.view_memo")),
            [memo],
        )

    def test_mixed_keys_in_the_generic_table_never_break_integer_lookups(self):
        """A UUID row must never reach the integer cast of another model."""
        memo = Memo.objects.create(title="Draft")
        for note in Note.objects.all():
            assign_perm("view_note", self.associate, note)
        assign_perm("view_tag", self.associate, self.tag)
        assign_perm("view_memo", self.associate, memo)
        self.assertEqual(
            list(get_objects_for_user(self.associate, "walls_testapp.view_memo")),
            [memo],
        )
        self.assertEqual(
            list(
                get_objects_for_user(
                    self.associate, "view_memo", Memo.objects.filter(title="Draft")
                )
            ),
            [memo],
        )

    def test_queryset_manager_and_model_as_klass(self):
        assign_perm("view_matter", self.associate, Matter.objects.all())
        narrowed = Matter.objects.filter(name__startswith="Acme")
        self.assertEqual(
            list(get_objects_for_user(self.associate, "view_matter", narrowed)),
            [self.acme],
        )
        self.assertEqual(
            get_objects_for_user(self.associate, "view_matter", Matter.objects).count(),
            2,
        )

    def test_global_permissions(self):
        assign_perm("walls_testapp.view_matter", self.associate)
        fresh = type(self.associate).objects.get(pk=self.associate.pk)
        self.assertEqual(
            get_objects_for_user(fresh, "walls_testapp.view_matter").count(), 2
        )
        self.assertEqual(
            get_objects_for_user(
                fresh, "walls_testapp.view_matter", accept_global_perms=False
            ).count(),
            0,
        )
        # A global permission covers its half of an "all" rule only.
        assign_perm("change_matter", fresh, self.acme)
        both = ["walls_testapp.view_matter", "walls_testapp.change_matter"]
        self.assertEqual(list(get_objects_for_user(fresh, both)), [self.acme])
        self.assertEqual(get_objects_for_user(fresh, both, any_perm=True).count(), 2)

    def test_superusers_and_anonymous_users(self):
        boss = make_user("boss", is_superuser=True)
        self.assertEqual(
            get_objects_for_user(boss, "walls_testapp.view_matter").count(), 2
        )
        self.assertEqual(
            get_objects_for_user(
                boss, "walls_testapp.view_matter", with_superuser=False
            ).count(),
            0,
        )
        assign_perm("view_matter", get_anonymous_user(), self.acme)
        self.assertEqual(
            list(get_objects_for_user(AnonymousUser(), "walls_testapp.view_matter")),
            [self.acme],
        )

    def test_empty_permission_list_means_any_grant(self):
        assign_perm("view_matter", self.associate, self.acme)
        self.assertEqual(
            list(get_objects_for_user(self.associate, [], Matter)), [self.acme]
        )

    def test_unknown_codenames_match_nothing(self):
        assign_perm("view_matter", self.associate, self.acme)
        self.assertEqual(
            list(get_objects_for_user(self.associate, "no_such_perm", Matter)), []
        )
        self.assertEqual(
            list(
                get_objects_for_user(
                    self.associate,
                    ["view_matter", "no_such_perm"],
                    Matter,
                    any_perm=True,
                )
            ),
            [self.acme],
        )

    def test_inconsistent_arguments_are_rejected(self):
        with self.assertRaises(MixedContentTypeError):
            get_objects_for_user(
                self.associate, ["walls_testapp.view_matter", "auth.change_group"]
            )
        with self.assertRaises(MixedContentTypeError):
            get_objects_for_user(self.associate, "walls_testapp.view_matter", Artifact)
        with self.assertRaises(MixedContentTypeError):
            get_objects_for_user(
                self.associate, ["walls_testapp.view_matter", "walls_testapp.view_note"]
            )
        with self.assertRaises(WrongAppError):
            get_objects_for_user(self.associate, "view_matter")


class ObjectsForGroupTests(WallsTestCase):
    def test_object_and_global_permissions(self):
        assign_perm("view_matter", self.team, self.acme)
        assign_perm("change_matter", self.team, self.acme)
        assign_perm("view_matter", self.team, self.merger)
        self.assertEqual(
            get_objects_for_group(self.team, "walls_testapp.view_matter").count(), 2
        )
        both = ["view_matter", "change_matter"]
        self.assertEqual(
            list(get_objects_for_group(self.team, both, Matter)), [self.acme]
        )
        self.assertEqual(
            get_objects_for_group(self.team, both, Matter, any_perm=True).count(), 2
        )
        self.assertEqual(get_objects_for_group(self.team, [], Matter).count(), 2)

        other = make_group()
        assign_perm("walls_testapp.view_matter", other)
        self.assertEqual(
            get_objects_for_group(other, "walls_testapp.view_matter").count(), 2
        )
        self.assertEqual(
            get_objects_for_group(
                other, "walls_testapp.view_matter", accept_global_perms=False
            ).count(),
            0,
        )

    def test_generic_tables(self):
        assign_perm("view_note", self.team, self.acme_note)
        self.assertEqual(
            list(get_objects_for_group(self.team, "walls_testapp.view_note")),
            [self.acme_note],
        )

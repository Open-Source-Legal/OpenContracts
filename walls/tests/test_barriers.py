"""Ethical walls: screens, restricted walls, holds, cascades."""

from datetime import timedelta

from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.test import override_settings
from django.utils import timezone

from walls import barriers
from walls.core import ObjectPermissionChecker
from walls.exceptions import WallViolation
from walls.mixins import WalledSuperuserMixin
from walls.models import Wall, WallObject, WallParty
from walls.shortcuts import (
    assign_perm,
    get_objects_for_user,
    get_perms,
    get_users_with_perms,
)
from walls.testapp.models import Artifact, Matter, Note
from walls.tests.base import WallsTestCase, make_group, make_user, permission
from walls.utils import get_anonymous_user

VIEW = "walls_testapp.view_matter"


class WallsCase(WallsTestCase):
    def setUp(self):
        super().setUp()
        # Everybody starts with access to both matters.
        for user in (self.associate, self.partner, self.outsider):
            for matter in (self.acme, self.merger):
                assign_perm("view_matter", user, matter)
                assign_perm("change_matter", user, matter)

    def visible(self, user, perm=VIEW):
        return set(get_objects_for_user(user, perm))


class ScreenTests(WallsCase):
    """An EXCLUDE wall keeps the listed parties out; everyone else is unaffected."""

    def test_a_screened_user_loses_access_however_it_was_granted(self):
        barriers.screen(
            "Lateral hire - Acme",
            parties=[self.associate],
            objects=[self.acme],
            reason="Acted for Beta at previous firm",
            reference="CONF-2291",
        )
        self.assertTrue(barriers.is_walled(self.associate, self.acme))
        self.assertFalse(barriers.is_walled(self.associate, self.merger))
        self.assertFalse(barriers.is_walled(self.partner, self.acme))

        self.assertEqual(self.visible(self.associate), {self.merger})
        self.assertEqual(self.visible(self.partner), {self.acme, self.merger})
        self.assertEqual(get_perms(self.associate, self.acme), [])
        self.assertFalse(self.associate.has_perm(VIEW, self.acme))
        self.assertTrue(self.associate.has_perm(VIEW, self.merger))
        self.assertTrue(self.partner.has_perm(VIEW, self.acme))

    def test_a_negative_group_screens_every_member(self):
        conflicted = make_group("conflicted")
        self.associate.groups.add(conflicted)
        barriers.screen("Group screen", parties=[conflicted], objects=[self.acme])

        self.assertEqual(self.visible(self.associate), {self.merger})
        self.assertEqual(self.visible(self.outsider), {self.acme, self.merger})

        # Membership is evaluated live: joining the group is enough.
        self.outsider.groups.add(conflicted)
        self.assertEqual(self.visible(self.outsider), {self.merger})
        self.associate.groups.remove(conflicted)
        self.assertEqual(self.visible(self.associate), {self.acme, self.merger})

    def test_a_screen_beats_group_grants_and_model_level_permissions(self):
        assign_perm("review_matter", self.team, self.acme)
        assign_perm("walls_testapp.delete_matter", self.partner)
        partner = type(self.partner).objects.get(pk=self.partner.pk)
        self.assertIn(
            self.acme, get_objects_for_user(partner, "walls_testapp.delete_matter")
        )
        self.assertIn(
            self.acme, get_objects_for_user(partner, "walls_testapp.review_matter")
        )

        barriers.screen("Partner screen", parties=[partner], objects=[self.acme])
        for perm in ("view_matter", "review_matter", "delete_matter"):
            self.assertNotIn(
                self.acme, get_objects_for_user(partner, f"walls_testapp.{perm}")
            )
        self.assertEqual(get_perms(partner, self.acme), [])

    def test_removing_a_party_or_an_object_lifts_the_screen(self):
        wall = barriers.screen("Temp", parties=[self.associate], objects=[self.acme])
        self.assertEqual(wall.remove_parties(self.associate), 1)
        self.assertFalse(barriers.is_walled(self.associate, self.acme))

        wall.add_parties(self.associate)
        self.assertTrue(barriers.is_walled(self.associate, self.acme))
        self.assertEqual(wall.unprotect(self.acme), 1)
        self.assertFalse(barriers.is_walled(self.associate, self.acme))
        self.assertEqual(wall.unprotect(self.acme), 0)
        self.assertEqual(wall.remove_parties(self.outsider), 0)

    def test_adding_twice_is_harmless(self):
        wall = barriers.screen("Twice", parties=[self.associate], objects=[self.acme])
        self.assertEqual(
            wall.add_parties(self.associate, self.team),
            [wall.parties.get(group=self.team)],
        )
        self.assertEqual(
            wall.protect(self.acme, [self.merger]),
            [wall.protected_objects.get(object_pk=str(self.merger.pk))],
        )
        self.assertEqual(wall.parties.count(), 2)
        self.assertEqual(wall.protected_objects.count(), 2)

    def test_protect_accepts_querysets_and_mixed_models(self):
        wall = barriers.screen("Bulk", parties=[self.associate])
        wall.protect(Matter.objects.all(), self.acme_note, [self.acme_artifact])
        self.assertEqual(wall.protected_objects.count(), 4)
        self.assertTrue(barriers.is_walled(self.associate, self.acme_note))
        self.assertTrue(barriers.is_walled(self.associate, self.merger))


class RestrictedWallTests(WallsCase):
    """An INCLUDE wall keeps everybody out except the listed parties."""

    def test_only_listed_parties_keep_their_access(self):
        barriers.restrict(
            "Project Falcon deal team", parties=[self.team], objects=[self.merger]
        )
        self.assertEqual(self.visible(self.partner), {self.acme, self.merger})
        self.assertEqual(self.visible(self.associate), {self.acme})
        self.assertEqual(self.visible(self.outsider), {self.acme})
        self.assertFalse(self.associate.has_perm(VIEW, self.merger))

    def test_being_listed_is_not_a_grant(self):
        newcomer = make_user("newcomer")
        barriers.restrict("Falcon", parties=[newcomer], objects=[self.merger])
        self.assertFalse(barriers.is_walled(newcomer, self.merger))
        self.assertFalse(newcomer.has_perm(VIEW, self.merger))
        self.assertEqual(self.visible(newcomer), set())

    def test_an_empty_restricted_wall_locks_everyone_out(self):
        barriers.restrict("Sealed", objects=[self.merger])
        for user in (self.associate, self.partner, self.outsider):
            self.assertEqual(self.visible(user), {self.acme})

    def test_a_screen_inside_a_restricted_wall_still_applies(self):
        barriers.restrict("Falcon", parties=[self.team], objects=[self.merger])
        barriers.screen(
            "Falcon conflict", parties=[self.partner], objects=[self.merger]
        )
        self.assertEqual(self.visible(self.partner), {self.acme})

    def test_anonymous_visitors_are_outside_every_restricted_wall(self):
        anonymous = get_anonymous_user()
        assign_perm("view_matter", anonymous, self.merger)
        self.assertEqual(self.visible(AnonymousUser()), {self.merger})
        barriers.restrict("Falcon", parties=[self.team], objects=[self.merger])
        self.assertEqual(self.visible(AnonymousUser()), set())
        self.assertTrue(barriers.is_walled(AnonymousUser(), self.merger))
        self.assertFalse(AnonymousUser().has_perm(VIEW, self.merger))


class ScopeAndHoldTests(WallsCase):
    def test_a_scoped_wall_only_blocks_its_permissions(self):
        barriers.screen(
            "Read-only for the associate",
            parties=[self.associate],
            objects=[self.acme],
            permissions=["walls_testapp.change_matter"],
        )
        self.assertEqual(get_perms(self.associate, self.acme), ["view_matter"])
        self.assertIn(self.acme, self.visible(self.associate))
        self.assertNotIn(
            self.acme, self.visible(self.associate, "walls_testapp.change_matter")
        )
        # "Blocked for everything" is asked with perm=None.
        self.assertFalse(barriers.is_walled(self.associate, self.acme))
        self.assertTrue(barriers.is_walled(self.associate, self.acme, "change_matter"))
        self.assertEqual(
            barriers.blocked_codenames(
                self.associate, self.acme, ["view_matter", "change_matter"]
            ),
            {"change_matter"},
        )

    def test_a_legal_hold_freezes_objects_for_everyone(self):
        hold = barriers.hold(
            "Litigation hold - Acme",
            objects=[self.acme],
            permissions=["walls_testapp.change_matter", "walls_testapp.delete_matter"],
            reference="HOLD-17",
        )
        self.assertEqual(hold.kind, Wall.Kind.INCLUDE)
        boss = make_user("boss", is_superuser=True)
        for user in (self.associate, self.partner, boss):
            may = ObjectPermissionChecker(user).has_perm
            self.assertTrue(may(VIEW, self.acme))
            self.assertFalse(may("walls_testapp.change_matter", self.acme))
            self.assertFalse(may("walls_testapp.delete_matter", self.acme))
            self.assertTrue(may("walls_testapp.change_matter", self.merger))
        self.assertFalse(
            self.partner.has_perm("walls_testapp.change_matter", self.acme)
        )
        with self.assertRaises(ValueError):
            barriers.hold("Too broad", objects=[self.acme], permissions=[])

    def test_any_perm_passes_through_an_unblocked_permission(self):
        barriers.screen(
            "No edits",
            parties=[self.associate],
            objects=[self.acme],
            permissions=["walls_testapp.change_matter"],
        )
        both = ["walls_testapp.view_matter", "walls_testapp.change_matter"]
        self.assertEqual(set(get_objects_for_user(self.associate, both)), {self.merger})
        self.assertEqual(
            set(get_objects_for_user(self.associate, both, any_perm=True)),
            {self.acme, self.merger},
        )


class LifecycleTests(WallsCase):
    def test_inactive_future_and_expired_walls_do_not_apply(self):
        now = timezone.now()
        wall = barriers.screen("Timed", parties=[self.associate], objects=[self.acme])
        self.assertTrue(wall.is_in_force())

        cases = [
            ({"is_active": False}, False),
            ({"is_active": True, "starts_at": now + timedelta(days=1)}, False),
            (
                {
                    "starts_at": now - timedelta(days=2),
                    "expires_at": now - timedelta(days=1),
                },
                False,
            ),
            (
                {
                    "starts_at": now - timedelta(days=1),
                    "expires_at": now + timedelta(days=1),
                },
                True,
            ),
            ({"starts_at": None, "expires_at": None}, True),
        ]
        for fields, in_force in cases:
            with self.subTest(fields=fields):
                Wall.objects.filter(pk=wall.pk).update(**fields)
                wall.refresh_from_db()
                self.assertEqual(wall.is_in_force(), in_force)
                self.assertEqual(
                    barriers.is_walled(self.associate, self.acme), in_force
                )
                self.assertEqual(
                    Wall.objects.in_force().filter(pk=wall.pk).exists(), in_force
                )

    def test_validation_and_constraints(self):
        now = timezone.now()
        with self.assertRaises(ValidationError):
            Wall(
                name="Backwards", starts_at=now, expires_at=now - timedelta(1)
            ).full_clean()
        wall = Wall.objects.create(name="Constraints")
        with self.assertRaises(IntegrityError), transaction.atomic():
            WallParty.objects.create(wall=wall)  # neither user nor group
        with self.assertRaises(IntegrityError), transaction.atomic():
            WallParty.objects.create(wall=wall, user=self.associate, group=self.team)
        WallParty.objects.create(wall=wall, user=self.associate)
        with self.assertRaises(IntegrityError), transaction.atomic():
            WallParty.objects.create(wall=wall, user=self.associate)
        self.assertEqual(str(wall.parties.get()), f"Constraints | {self.associate}")
        self.assertEqual(wall.parties.get().principal, self.associate)
        self.assertIn("Constraints", str(wall.protect(self.acme)[0]))

    def test_deleting_a_wall_or_a_party_lifts_it(self):
        wall = barriers.screen("Gone", parties=[self.associate], objects=[self.acme])
        self.assertEqual(list(Wall.objects.protecting(self.acme)), [wall])
        wall.delete()
        self.assertFalse(barriers.is_walled(self.associate, self.acme))
        self.assertEqual(WallObject.objects.count(), 0)

        wall = barriers.screen(
            "User gone", parties=[self.associate], objects=[self.acme]
        )
        self.associate.delete()
        self.assertEqual(wall.parties.count(), 0)

    def test_enforcement_can_be_switched_off(self):
        barriers.screen("Off", parties=[self.associate], objects=[self.acme])
        with override_settings(WALLS_ENFORCE_WALLS=False):
            self.assertFalse(barriers.is_walled(self.associate, self.acme))
            self.assertEqual(self.visible(self.associate), {self.acme, self.merger})
            self.assertTrue(self.associate.has_perm(VIEW, self.acme))
            self.assertFalse(barriers.WallRing(self.acme))
            self.assertEqual(barriers.walls_between(self.associate, self.acme), [])

    def test_unsaved_objects_are_never_walled(self):
        self.assertFalse(barriers.is_walled(self.associate, Matter(name="new")))
        self.assertEqual(
            barriers.blocked_codenames(self.associate, Matter(name="new"), ["x"]), set()
        )


class SuperuserTests(WallsCase):
    def setUp(self):
        super().setUp()
        self.boss = make_user("boss", is_superuser=True)
        barriers.screen("Boss conflict", parties=[self.boss], objects=[self.acme])

    def test_walls_bind_superusers_by_default(self):
        may = ObjectPermissionChecker(self.boss).has_perm
        self.assertFalse(may(VIEW, self.acme))
        self.assertTrue(may(VIEW, self.merger))
        # A superuser holds even codenames that are not model permissions...
        self.assertTrue(may("walls_testapp.not_a_real_perm", self.merger))
        # ...but not behind a wall that blocks everything.
        self.assertFalse(may("walls_testapp.not_a_real_perm", self.acme))
        self.assertEqual(self.visible(self.boss), {self.merger})
        self.assertEqual(get_perms(self.boss, self.acme), [])
        self.assertEqual(len(get_perms(self.boss, self.merger)), 5)

    def test_django_answers_has_perm_for_superusers_before_any_backend(self):
        """Documented limit: only ``WalledSuperuserMixin`` reaches this call."""
        self.assertTrue(self.boss.has_perm(VIEW, self.acme))

        class DjangoSuperuser:
            def has_perm(self, perm, obj=None):
                return True

        class WalledSuperuser(WalledSuperuserMixin, DjangoSuperuser):
            is_active = is_superuser = True
            pk = self.boss.pk
            groups = self.boss.groups

        walled = WalledSuperuser()
        self.assertFalse(walled.has_perm(VIEW, self.acme))
        self.assertTrue(walled.has_perm(VIEW, self.merger))
        self.assertTrue(walled.has_perm(VIEW))

    @override_settings(WALLS_SUPERUSER_BYPASSES_WALLS=True)
    def test_superusers_can_be_exempted(self):
        self.assertTrue(ObjectPermissionChecker(self.boss).has_perm(VIEW, self.acme))
        self.assertEqual(self.visible(self.boss), {self.acme, self.merger})
        self.assertNotIn(
            self.boss,
            type(self.boss).objects.filter(
                barriers.WallRing(self.acme).walled_users_q()
            ),
        )


class CascadeTests(WallsCase):
    """Walling a parent walls its children once the link is declared."""

    def setUp(self):
        super().setUp()
        barriers.register_cascade(Artifact, Matter, via="matter")
        barriers.register_cascade(
            Note, Artifact, via=lambda artifacts: Q(artifact__in=artifacts)
        )
        self.addCleanup(barriers.unregister_cascade, Artifact)
        self.addCleanup(barriers.unregister_cascade, Note, Artifact)
        for doc in Artifact.objects.all():
            assign_perm("view_artifact", self.associate, doc)
        for note in Note.objects.all():
            assign_perm("view_note", self.associate, note)

    def test_children_and_grandchildren_follow_the_parent(self):
        barriers.screen("Acme screen", parties=[self.associate], objects=[self.acme])
        self.assertEqual(
            set(get_objects_for_user(self.associate, "walls_testapp.view_artifact")),
            {self.merger_artifact, self.loose_artifact},
        )
        self.assertEqual(
            set(get_objects_for_user(self.associate, "walls_testapp.view_note")),
            {self.merger_note},
        )
        self.assertTrue(barriers.is_walled(self.associate, self.acme_artifact))
        self.assertTrue(barriers.is_walled(self.associate, self.acme_note))
        self.assertFalse(barriers.is_walled(self.associate, self.loose_artifact))
        self.assertFalse(
            self.associate.has_perm("walls_testapp.view_note", self.acme_note)
        )
        self.assertEqual(get_perms(self.associate, self.acme_artifact), [])

    def test_new_children_are_covered_without_touching_the_wall(self):
        barriers.restrict("Falcon", parties=[self.team], objects=[self.merger])
        late = Artifact.objects.create(matter=self.merger, title="Late artifact")
        assign_perm("view_artifact", self.associate, late)
        self.assertTrue(barriers.is_walled(self.associate, late))
        self.assertFalse(barriers.is_walled(self.partner, late))
        late.matter = self.acme
        late.save()
        self.assertFalse(barriers.is_walled(self.associate, late))

    def test_scoped_walls_cascade_for_the_childs_own_permissions(self):
        barriers.hold(
            "Hold",
            objects=[self.acme],
            permissions=[
                "walls_testapp.delete_matter",
                "walls_testapp.delete_artifact",
            ],
        )
        self.assertTrue(
            barriers.is_walled(self.partner, self.acme_artifact, "delete_artifact")
        )
        self.assertFalse(
            barriers.is_walled(self.partner, self.acme_artifact, "view_artifact")
        )
        self.assertFalse(
            barriers.is_walled(self.partner, self.acme_note, "delete_note")
        )

    def test_explanations_and_rings_see_cascaded_walls(self):
        wall = barriers.screen(
            "Acme screen", parties=[self.associate], objects=[self.acme]
        )
        self.assertEqual(barriers.walls_between(self.associate, self.acme_note), [wall])
        self.assertEqual(barriers.WallRing(self.acme_artifact).walls, [wall])
        self.assertEqual(barriers.WallRing(self.merger_artifact).walls, [])

    def test_registration_helpers(self):
        self.assertEqual(barriers.cascades_for(Artifact)[0][0], Matter)
        barriers.register_cascade(Artifact, Matter, via="matter")  # replaces
        self.assertEqual(len(barriers.cascades_for(Artifact)), 1)
        barriers.unregister_cascade(Artifact, Matter)
        self.assertEqual(barriers.cascades_for(Artifact), [])

    def test_cycles_terminate(self):
        barriers.register_cascade(Matter, Artifact, via="artifacts")
        self.addCleanup(barriers.unregister_cascade, Matter)
        barriers.screen("Loop", parties=[self.associate], objects=[self.acme])
        self.assertTrue(barriers.is_walled(self.associate, self.acme_artifact))
        self.assertEqual(barriers.WallRing(self.acme_artifact).walls[0].name, "Loop")


class CheckerAndReportingTests(WallsCase):
    def test_checker_prefetch_applies_walls_in_one_extra_query(self):
        barriers.screen("Screen", parties=[self.associate], objects=[self.acme])
        checker = ObjectPermissionChecker(self.associate)
        get_perms(self.outsider, self.acme)  # warm caches
        with self.assertNumQueries(4):  # keys, user grants, group grants, walls
            checker.prefetch_perms(Matter.objects.all())
        with self.assertNumQueries(0):
            self.assertFalse(checker.has_perm("view_matter", self.acme))
            self.assertTrue(checker.has_perm("view_matter", self.merger))
            self.assertEqual(checker.get_perms(self.acme), [])

    @override_settings(WALLS_AUTO_PREFETCH=True)
    def test_auto_prefetch_applies_walls(self):
        barriers.screen("Screen", parties=[self.associate], objects=[self.acme])
        checker = ObjectPermissionChecker(self.associate)
        self.assertEqual(checker.get_perms(self.acme), [])
        self.assertEqual(
            sorted(checker.get_perms(self.merger)), ["change_matter", "view_matter"]
        )

    def test_raw_grants_stay_visible_for_administration(self):
        barriers.screen("Screen", parties=[self.associate], objects=[self.acme])
        checker = ObjectPermissionChecker(self.associate)
        self.assertEqual(
            sorted(checker.get_user_perms(self.acme)), ["change_matter", "view_matter"]
        )
        self.assertIn(
            self.associate,
            get_users_with_perms(self.acme, attach_perms=True, respect_walls=False),
        )

    def test_who_can_still_reach_an_object(self):
        barriers.screen("Screen", parties=[self.associate], objects=[self.acme])
        self.assertEqual(
            set(get_users_with_perms(self.acme)), {self.partner, self.outsider}
        )
        self.assertEqual(
            set(get_users_with_perms(self.acme, attach_perms=True)),
            {self.partner, self.outsider},
        )
        barriers.restrict("Team only", parties=[self.team], objects=[self.acme])
        self.assertEqual(set(get_users_with_perms(self.acme)), {self.partner})
        attached = get_users_with_perms(self.acme, attach_perms=True)
        self.assertEqual(attached, {self.partner: ["change_matter", "view_matter"]})

    def test_scoped_walls_trim_attached_permissions(self):
        barriers.screen(
            "No edits",
            parties=[self.associate],
            objects=[self.acme],
            permissions=["walls_testapp.change_matter"],
        )
        attached = get_users_with_perms(self.acme, attach_perms=True)
        self.assertEqual(attached[self.associate], ["view_matter"])
        self.assertEqual(attached[self.partner], ["change_matter", "view_matter"])
        # The plain queryset only drops users who are walled off completely.
        self.assertIn(self.associate, get_users_with_perms(self.acme))

    def test_explain(self):
        assign_perm("review_matter", self.team, self.acme)
        granted = barriers.explain(
            self.partner, self.acme, "walls_testapp.review_matter"
        )
        self.assertEqual(
            granted,
            {
                "allowed": True,
                "granted": True,
                "sources": [f"group:{self.team.name}"],
                "walled": False,
                "walls": [],
            },
        )
        wall = barriers.screen("Screen", parties=[self.partner], objects=[self.acme])
        blocked = barriers.explain(self.partner, self.acme, "view_matter")
        self.assertEqual(blocked["sources"], ["user"])
        self.assertEqual(blocked["walls"], [wall])
        self.assertFalse(blocked["allowed"])
        nothing = barriers.explain(make_user(), self.merger, "view_matter")
        self.assertEqual((nothing["allowed"], nothing["granted"]), (False, False))
        boss = make_user("boss", is_superuser=True)
        self.assertEqual(
            barriers.explain(boss, self.merger, "view_matter")["sources"], ["superuser"]
        )

    def test_require_unwalled(self):
        barriers.screen("Screen", parties=[self.associate], objects=[self.acme])
        barriers.require_unwalled(self.partner, self.acme)
        with self.assertRaises(WallViolation):
            barriers.require_unwalled(self.associate, self.acme)

    def test_exclude_walled_composes_with_custom_querysets(self):
        barriers.screen("Screen", parties=[self.associate], objects=[self.acme])
        everything = Matter.objects.all()
        self.assertEqual(
            list(barriers.exclude_walled(everything, self.associate)), [self.merger]
        )
        self.assertEqual(barriers.exclude_walled(everything, self.partner).count(), 2)
        self.assertEqual(
            list(Matter.objects.filter(barriers.blocked_q(self.associate, Matter))),
            [self.acme],
        )
        with self.assertNumQueries(0):
            barriers.exclude_walled(everything, self.associate)
        with override_settings(WALLS_ENFORCE_WALLS=False):
            self.assertIs(
                barriers.exclude_walled(everything, self.associate), everything
            )

    def test_scope_permissions_can_be_given_as_rows(self):
        change = permission("change_matter")
        wall = barriers.screen(
            "Rows", parties=[self.associate], objects=[self.acme], permissions=[change]
        )
        self.assertEqual(list(wall.permissions.all()), [change])
        self.assertTrue(barriers.is_walled(self.associate, self.acme, change))

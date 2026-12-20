"""The audit trail of access-control changes."""

from django.contrib.auth.models import AnonymousUser
from django.http import HttpResponse
from django.test import RequestFactory, override_settings

from walls import audit, barriers
from walls.middleware import AuditActorMiddleware
from walls.models import AuditEvent, Wall, WallParty
from walls.shortcuts import (
    assign_perm,
    assign_perms,
    remove_perm,
    set_perms,
)
from walls.testapp.models import Matter
from walls.tests.base import WallsTestCase, permission

A = AuditEvent.Action


def actions():
    return list(AuditEvent.objects.order_by("id").values_list("action", flat=True))


class WallAuditTests(WallsTestCase):
    def test_the_life_of_a_wall_is_recorded_with_its_actor(self):
        with audit.actor(self.partner):
            wall = barriers.screen(
                "Lateral hire",
                parties=[self.associate, self.team],
                objects=[self.acme],
                reference="CONF-1",
            )
        self.assertEqual(
            actions(),
            [A.WALL_CREATED, A.PARTY_ADDED, A.PARTY_ADDED, A.OBJECT_PROTECTED],
        )
        created = AuditEvent.objects.get(action=A.WALL_CREATED)
        self.assertEqual(created.actor, self.partner)
        self.assertEqual(created.actor_repr, str(self.partner))
        self.assertEqual(created.wall, wall)
        self.assertEqual(created.detail["reference"], "CONF-1")
        self.assertEqual(wall.created_by, self.partner)
        self.assertEqual(wall.parties.first().added_by, self.partner)

        user_event = AuditEvent.objects.get(action=A.PARTY_ADDED, user=self.associate)
        self.assertEqual(user_event.principal_repr, str(self.associate))
        group_event = AuditEvent.objects.get(action=A.PARTY_ADDED, group=self.team)
        self.assertEqual(group_event.principal_repr, self.team.name)
        protected = AuditEvent.objects.get(action=A.OBJECT_PROTECTED)
        self.assertEqual(protected.object_pk, str(self.acme.pk))
        self.assertEqual(protected.content_type.model_class(), Matter)

        AuditEvent.objects.all().delete()
        wall.remove_parties(self.associate)
        wall.unprotect(self.acme)
        wall.is_active = False
        wall.save()
        wall.permissions.add(permission("change_matter"))
        self.assertEqual(
            actions(),
            [A.PARTY_REMOVED, A.OBJECT_RELEASED, A.WALL_UPDATED, A.WALL_UPDATED],
        )
        self.assertIsNone(AuditEvent.objects.first().actor)
        self.assertEqual(
            AuditEvent.objects.order_by("id").last().detail,
            {"permissions": "add", "codenames": ["change_matter"]},
        )

    def test_deleting_a_wall_leaves_one_readable_event(self):
        wall = barriers.screen("Gone", parties=[self.associate], objects=[self.acme])
        AuditEvent.objects.all().delete()
        wall.delete()
        event = AuditEvent.objects.get()
        self.assertEqual(event.action, A.WALL_DELETED)
        self.assertEqual(event.wall_name, "Gone")
        self.assertIsNone(event.wall)
        self.assertIn("wall_deleted", str(event))

    def test_events_survive_the_deletion_of_what_they_describe(self):
        wall = barriers.screen("Keep", parties=[self.associate], objects=[self.acme])
        name = str(self.associate)
        self.associate.delete()
        added = AuditEvent.objects.get(action=A.PARTY_ADDED)
        self.assertIsNone(added.user)
        self.assertEqual(added.principal_repr, name)
        # The cascaded removal is recorded without a link to the dying user.
        removed = AuditEvent.objects.get(action=A.PARTY_REMOVED)
        self.assertIsNone(removed.user)
        self.assertTrue(removed.principal_repr)
        self.assertIn("user_id", removed.detail)
        self.assertEqual(removed.wall, wall)

    def test_rows_created_through_the_orm_are_recorded_too(self):
        wall = Wall.objects.create(name="ORM")
        party = WallParty.objects.create(wall=wall, group=self.team)
        party.delete()
        self.assertEqual(actions(), [A.WALL_CREATED, A.PARTY_ADDED, A.PARTY_REMOVED])

    def test_bulk_deleting_walls_is_recorded_per_wall(self):
        barriers.screen("One", parties=[self.associate], objects=[self.acme])
        barriers.screen("Two", parties=[self.partner], objects=[self.merger])
        AuditEvent.objects.all().delete()
        Wall.objects.all().delete()
        self.assertEqual(
            sorted(
                AuditEvent.objects.filter(action=A.WALL_DELETED).values_list(
                    "wall_name", flat=True
                )
            ),
            ["One", "Two"],
        )

    @override_settings(WALLS_AUDIT_WALLS=False)
    def test_wall_auditing_can_be_switched_off(self):
        wall = barriers.screen("Quiet", parties=[self.associate], objects=[self.acme])
        wall.remove_parties(self.associate)
        wall.delete()
        self.assertEqual(AuditEvent.objects.count(), 0)

    def test_events_are_append_only(self):
        barriers.screen("Frozen", parties=[self.associate])
        event = AuditEvent.objects.first()
        event.wall_name = "tampered"
        with self.assertRaises(TypeError):
            event.save()


class GrantAuditTests(WallsTestCase):
    def test_grants_are_not_audited_by_default(self):
        assign_perm("view_matter", self.associate, self.acme)
        remove_perm("view_matter", self.associate, self.acme)
        self.assertEqual(AuditEvent.objects.count(), 0)

    @override_settings(WALLS_AUDIT_GRANTS=True)
    def test_every_write_path_is_recorded(self):
        with audit.actor(self.partner):
            assign_perm("view_matter", self.associate, self.acme)
            assign_perms(["change_matter", "delete_matter"], self.team, self.acme)
            assign_perm("view_matter", self.outsider, Matter.objects.all())
            assign_perm("review_matter", [self.associate, self.outsider], self.merger)
        grants = AuditEvent.objects.filter(action=A.GRANT)
        self.assertEqual(grants.count(), 1 + 2 + 2 + 2)
        self.assertEqual(set(grants.values_list("actor", flat=True)), {self.partner.pk})
        team_grants = grants.filter(group=self.team)
        self.assertEqual(
            sorted(team_grants.values_list("permission", flat=True)),
            ["change_matter", "delete_matter"],
        )

        AuditEvent.objects.all().delete()
        remove_perm("view_matter", self.associate, self.acme)
        remove_perm("view_matter", self.associate, self.acme)  # nothing left
        remove_perm("view_matter", self.outsider, Matter.objects.all())
        remove_perm("view_matter", self.outsider, [self.acme])
        remove_perm("review_matter", [self.associate, self.outsider], self.merger)
        set_perms(["delete_matter"], self.team, self.acme)
        revoked = AuditEvent.objects.filter(action=A.REVOKE)
        self.assertEqual(
            sorted(revoked.values_list("permission", "principal_repr")),
            sorted(
                [
                    ("view_matter", str(self.associate)),
                    ("view_matter", str(self.outsider)),
                    ("view_matter", str(self.outsider)),
                    ("view_matter", str(self.outsider)),
                    ("review_matter", str(self.associate)),
                    ("review_matter", str(self.outsider)),
                    ("change_matter", self.team.name),
                ]
            ),
        )
        self.assertEqual(
            AuditEvent.objects.filter(action=A.GRANT).get().permission, "delete_matter"
        )


class ActorTests(WallsTestCase):
    def test_actor_scopes_nest_and_ignore_anonymous_users(self):
        self.assertIsNone(audit.current_actor())
        with audit.actor(self.partner):
            self.assertEqual(audit.current_actor(), self.partner)
            with audit.actor(AnonymousUser()):
                self.assertIsNone(audit.current_actor())
            self.assertEqual(audit.current_actor(), self.partner)
        self.assertIsNone(audit.current_actor())

    def test_middleware_attributes_changes_to_the_request_user(self):
        seen = []

        def view(request):
            seen.append(audit.current_actor())
            barriers.screen("From a request", parties=[self.associate])
            return HttpResponse("ok")

        request = RequestFactory().get("/")
        request.user = self.partner
        self.assertEqual(AuditActorMiddleware(view)(request).status_code, 200)
        self.assertEqual(seen, [self.partner])
        self.assertIsNone(audit.current_actor())
        self.assertEqual(
            AuditEvent.objects.get(action=A.WALL_CREATED).actor, self.partner
        )

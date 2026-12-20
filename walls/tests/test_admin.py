"""Admin screens: object permissions, walls and the audit trail."""

from django.contrib.admin.sites import site
from django.test import override_settings
from django.urls import reverse

from walls import barriers
from walls.admin import GuardedInlineAdminMixin, ReinforcedGuardedModelAdmin
from walls.models import AuditEvent, Wall
from walls.shortcuts import assign_perm, get_perms
from walls.testapp.admin import MatterAdmin
from walls.testapp.models import Matter
from walls.tests.base import WallsTestCase, make_user


class AdminCase(WallsTestCase):
    def setUp(self):
        super().setUp()
        self.admin_user = make_user("admin", is_staff=True, is_superuser=True)
        self.client.force_login(self.admin_user)

    def url(self, name, *args):
        return reverse(f"admin:walls_testapp_matter_{name}", args=args)


class ObjectPermissionsAdminTests(AdminCase):
    def test_change_form_links_to_the_permissions_screen(self):
        response = self.client.get(self.url("change", self.acme.pk))
        self.assertContains(response, self.url("permissions", self.acme.pk))

    def test_overview_lists_stored_grants_even_behind_a_wall(self):
        assign_perm("change_matter", self.associate, self.acme)
        assign_perm("view_matter", self.team, self.acme)
        barriers.screen("Screen", parties=[self.associate], objects=[self.acme])
        response = self.client.get(self.url("permissions", self.acme.pk))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["users_perms"], {self.associate: ["change_matter"]}
        )
        self.assertEqual(response.context["groups_perms"], {self.team: ["view_matter"]})
        self.assertContains(response, f"user-manage/{self.associate.pk}/")
        self.assertContains(response, f"group-manage/{self.team.pk}/")
        self.assertContains(response, "breadcrumbs")

    def test_choosing_a_user_or_group_redirects_to_its_form(self):
        username = getattr(self.associate, type(self.associate).USERNAME_FIELD)
        response = self.client.post(
            self.url("permissions", self.acme.pk),
            {"user": username, "submit_manage_user": "x"},
        )
        self.assertRedirects(
            response,
            self.url("permissions_manage_user", self.acme.pk, self.associate.pk),
        )
        response = self.client.post(
            self.url("permissions", self.acme.pk),
            {"group": self.team.name, "submit_manage_group": "x"},
        )
        self.assertRedirects(
            response, self.url("permissions_manage_group", self.acme.pk, self.team.pk)
        )
        for data in (
            {"user": "nobody-like-this", "submit_manage_user": "x"},
            {"group": "no-such-group", "submit_manage_group": "x"},
        ):
            response = self.client.post(self.url("permissions", self.acme.pk), data)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "does not exist")

    @override_settings(WALLS_AUDIT_GRANTS=True)
    def test_user_form_adds_and_removes_grants_and_audits_the_actor(self):
        assign_perm("view_matter", self.associate, self.acme)
        url = self.url("permissions_manage_user", self.acme.pk, self.associate.pk)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["user_perms"]), ["view_matter"])
        self.assertEqual(
            response.context["form"].fields["permissions"].initial, ["view_matter"]
        )

        AuditEvent.objects.all().delete()  # the grant made above had no actor
        response = self.client.post(
            url, {"permissions": ["change_matter", "delete_matter"]}
        )
        self.assertRedirects(response, url)
        self.assertEqual(
            sorted(get_perms(self.associate, self.acme)),
            ["change_matter", "delete_matter"],
        )
        self.assertEqual(
            set(AuditEvent.objects.values_list("action", "actor")),
            {("grant", self.admin_user.pk), ("revoke", self.admin_user.pk)},
        )
        response = self.client.post(url, {"permissions": ["not_a_choice"]})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].errors)

    def test_group_form_adds_and_removes_grants(self):
        assign_perm("view_matter", self.team, self.acme)
        url = self.url("permissions_manage_group", self.acme.pk, self.team.pk)
        self.assertEqual(
            list(self.client.get(url).context["group_perms"]), ["view_matter"]
        )
        self.assertRedirects(
            self.client.post(url, {"permissions": ["change_matter"]}), url
        )
        self.assertEqual(get_perms(self.team, self.acme), ["change_matter"])

    def test_missing_objects_users_and_groups_are_404(self):
        for url in (
            self.url("permissions", 999999),
            self.url("permissions_manage_user", self.acme.pk, 999999),
            self.url("permissions_manage_user", 999999, self.associate.pk),
            self.url("permissions_manage_group", self.acme.pk, 999999),
        ):
            self.assertEqual(self.client.get(url).status_code, 404, url)

    def test_staff_without_change_permission_are_sent_away(self):
        staff = make_user("staff", is_staff=True)
        self.client.force_login(staff)
        for url in (
            self.url("permissions", self.acme.pk),
            self.url("permissions_manage_user", self.acme.pk, self.associate.pk),
            self.url("permissions_manage_group", self.acme.pk, self.team.pk),
        ):
            self.assertRedirects(
                self.client.get(url),
                reverse("admin:index"),
                fetch_redirect_response=False,
            )

    def test_changelist_can_be_narrowed_to_permitted_or_owned_objects(self):
        staff = make_user("staff", is_staff=True)
        assign_perm("view_matter", staff, self.acme)
        request = self.client.get("/").wsgi_request
        request.user = staff

        class Permitted(MatterAdmin):
            user_can_access_permitted_objects_only = True
            permitted_objects_perms = ("view_matter",)

        self.assertEqual(
            list(Permitted(Matter, site).get_queryset(request)), [self.acme]
        )
        request.user = self.admin_user
        self.assertEqual(Permitted(Matter, site).get_queryset(request).count(), 2)

        class Owned(MatterAdmin):
            user_can_access_owned_objects_only = True
            user_owned_objects_field = "matterusergrant__user"

        request.user = staff
        self.assertEqual(list(Owned(Matter, site).get_queryset(request)), [self.acme])

        class GroupOwned(MatterAdmin):
            user_can_access_owned_by_group_objects_only = True
            group_owned_objects_field = "mattergroupgrant__group"

        staff.groups.add(self.team)
        assign_perm("view_matter", self.team, self.merger)
        self.assertEqual(
            list(GroupOwned(Matter, site).get_queryset(request)), [self.merger]
        )

    def test_urls_can_be_left_out(self):
        class Plain(MatterAdmin):
            include_object_permissions_urls = False

        names = {pattern.name for pattern in Plain(Matter, site).get_urls()}
        self.assertNotIn("walls_testapp_matter_permissions", names)

    def test_reinforced_admin_requires_permissions_on_the_grant_tables(self):
        staff = make_user("staff", is_staff=True)
        assign_perm("walls_testapp.change_matter", staff)
        admin = ReinforcedGuardedModelAdmin(Matter, site)
        request = self.client.get("/").wsgi_request
        request.user = type(staff).objects.get(pk=staff.pk)
        index = reverse("admin:index")
        self.assertEqual(
            admin.obj_perms_manage_view(request, str(self.acme.pk)).url, index
        )
        self.assertEqual(
            admin.obj_perms_manage_user_view(
                request, str(self.acme.pk), str(staff.pk)
            ).url,
            index,
        )
        self.assertEqual(
            admin.obj_perms_manage_group_view(
                request, str(self.acme.pk), str(self.team.pk)
            ).url,
            index,
        )
        for codename in (
            "view_userobjectpermission",
            "view_groupobjectpermission",
            "change_userobjectpermission",
            "change_groupobjectpermission",
        ):
            assign_perm(f"walls.{codename}", staff)
        request.user = type(staff).objects.get(pk=staff.pk)
        request.session = self.client.session
        self.assertEqual(
            admin.obj_perms_manage_view(request, str(self.acme.pk)).status_code, 200
        )

    def test_inline_mixin_checks_object_permissions(self):
        class Inline(GuardedInlineAdminMixin):
            model = Matter

        staff = make_user("staff", is_staff=True)
        assign_perm("change_matter", staff, self.acme)
        request = self.client.get("/").wsgi_request
        request.user = staff
        inline = Inline()
        self.assertTrue(inline.has_change_permission(request, self.acme))
        self.assertFalse(inline.has_change_permission(request, self.merger))
        self.assertFalse(inline.has_change_permission(request))
        self.assertFalse(inline.has_add_permission(request, self.acme))
        self.assertFalse(inline.has_view_permission(request))
        self.assertFalse(inline.has_delete_permission(request, self.acme))


class WallAdminTests(AdminCase):
    def test_walls_can_be_created_and_edited_with_an_audited_actor(self):
        response = self.client.post(
            reverse("admin:walls_wall_add"),
            {
                "name": "Admin made",
                "kind": Wall.Kind.EXCLUDE,
                "reason": "",
                "reference": "CONF-9",
                "is_active": "on",
                "parties-TOTAL_FORMS": "1",
                "parties-INITIAL_FORMS": "0",
                "parties-0-user": str(self.associate.pk),
                "parties-0-group": "",
                "parties-0-note": "screened",
                "protected_objects-TOTAL_FORMS": "0",
                "protected_objects-INITIAL_FORMS": "0",
            },
        )
        self.assertEqual(response.status_code, 302, getattr(response, "context", None))
        wall = Wall.objects.get(name="Admin made")
        self.assertEqual(wall.created_by, self.admin_user)
        party = wall.parties.get()
        self.assertEqual(
            (party.user, party.added_by), (self.associate, self.admin_user)
        )
        self.assertEqual(
            set(AuditEvent.objects.values_list("action", "actor")),
            {("wall_created", self.admin_user.pk), ("party_added", self.admin_user.pk)},
        )

        self.assertEqual(
            self.client.get(
                reverse("admin:walls_wall_change", args=[wall.pk])
            ).status_code,
            200,
        )
        self.client.post(
            reverse("admin:walls_wall_delete", args=[wall.pk]), {"post": "yes"}
        )
        self.assertFalse(Wall.objects.exists())
        self.assertEqual(
            AuditEvent.objects.get(action="wall_deleted").actor, self.admin_user
        )

    def test_changelist_warns_when_enforcement_is_off(self):
        barriers.screen("Listed", parties=[self.associate])
        url = reverse("admin:walls_wall_changelist")
        self.assertNotContains(self.client.get(url), "switched off")
        with override_settings(WALLS_ENFORCE_WALLS=False):
            self.assertContains(self.client.get(url), "switched off")
        self.client.post(
            url,
            {
                "action": "delete_selected",
                "_selected_action": [Wall.objects.get().pk],
                "post": "yes",
            },
        )
        self.assertFalse(Wall.objects.exists())

    def test_audit_trail_is_read_only(self):
        barriers.screen("Audited", parties=[self.associate])
        event = AuditEvent.objects.first()
        self.assertEqual(
            self.client.get(reverse("admin:walls_auditevent_changelist")).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(reverse("admin:walls_auditevent_add")).status_code, 403
        )
        change = reverse("admin:walls_auditevent_change", args=[event.pk])
        self.assertEqual(self.client.get(change).status_code, 200)
        self.assertEqual(self.client.post(change, {"wall_name": "x"}).status_code, 403)
        self.assertEqual(
            self.client.post(
                reverse("admin:walls_auditevent_delete", args=[event.pk]),
                {"post": "yes"},
            ).status_code,
            403,
        )

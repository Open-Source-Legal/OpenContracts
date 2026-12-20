"""View mixins, decorators and the template tag."""

from asgiref.sync import async_to_sync
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.http import Http404, HttpResponse
from django.template import Context, Template, TemplateSyntaxError
from django.test import RequestFactory, override_settings
from django.views.generic import DetailView, ListView, View

from walls.core import ObjectPermissionChecker
from walls.decorators import (
    permission_required,
    permission_required_or_403,
    permission_required_or_404,
)
from walls.exceptions import NotUserNorGroup, WallsError
from walls.mixins import (
    LoginRequiredMixin,
    PermissionListMixin,
    PermissionRequiredMixin,
)
from walls.shortcuts import assign_perm
from walls.testapp.models import Matter
from walls.tests.base import WallsTestCase

VIEW = "walls_testapp.view_matter"
CHANGE = "walls_testapp.change_matter"
# Explicit, so the tests do not depend on the host project's LOGIN_URL.
LOGIN = "/sign-in/"


class ViewCase(WallsTestCase):
    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()
        assign_perm("view_matter", self.associate, self.acme)

    def request(self, user, path="/matters/"):
        request = self.factory.get(path)
        request.user = user
        return request


class MixinTests(ViewCase):
    def matter_view(self, **attrs):
        base = {"model": Matter, "permission_required": VIEW, "login_url": LOGIN}

        class MatterView(PermissionRequiredMixin, DetailView):
            def render_to_response(self, context, **kwargs):
                return HttpResponse(self.object.name)

        for name, value in {**base, **attrs}.items():
            setattr(MatterView, name, value)
        return MatterView.as_view()

    def test_holder_gets_through_others_are_redirected_to_login(self):
        view = self.matter_view()
        self.assertEqual(
            view(self.request(self.associate), pk=self.acme.pk).content, b"Acme v. Beta"
        )
        response = view(self.request(self.outsider), pk=self.acme.pk)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "/sign-in/?next=/matters/")

    def test_403_404_and_exceptions(self):
        request = self.request(self.outsider)
        self.assertEqual(
            self.matter_view(return_403=True)(request, pk=self.acme.pk).status_code, 403
        )
        self.assertEqual(
            self.matter_view(return_404=True)(request, pk=self.acme.pk).status_code, 404
        )
        with self.assertRaises(PermissionDenied):
            self.matter_view(return_403=True, raise_exception=True)(
                request, pk=self.acme.pk
            )
        with override_settings(WALLS_RAISE_403=True), self.assertRaises(
            PermissionDenied
        ):
            self.matter_view(return_403=True)(request, pk=self.acme.pk)
        with override_settings(WALLS_RAISE_404=True), self.assertRaises(Http404):
            self.matter_view(return_404=True)(request, pk=self.acme.pk)
        with override_settings(GUARDIAN_RAISE_403=True), self.assertRaises(
            PermissionDenied
        ):
            self.matter_view(return_403=True)(request, pk=self.acme.pk)

    def test_any_perm_global_perms_and_failure_hook(self):
        request = self.request(self.associate)
        both = [VIEW, CHANGE]
        self.assertEqual(
            self.matter_view(permission_required=both, return_403=True)(
                request, pk=self.acme.pk
            ).status_code,
            403,
        )
        self.assertEqual(
            self.matter_view(permission_required=both, any_perm=True)(
                request, pk=self.acme.pk
            ).status_code,
            200,
        )

        assign_perm(CHANGE, self.outsider)
        holder = type(self.outsider).objects.get(pk=self.outsider.pk)
        view = self.matter_view(permission_required=CHANGE, return_403=True)
        self.assertEqual(view(self.request(holder), pk=self.acme.pk).status_code, 403)
        view = self.matter_view(permission_required=CHANGE, accept_global_perms=True)
        self.assertEqual(view(self.request(holder), pk=self.acme.pk).status_code, 200)

        failures = []
        view = self.matter_view(
            return_403=True,
            on_permission_check_fail=lambda self, request, response, obj=None: failures.append(
                obj
            ),
        )
        view(self.request(self.outsider), pk=self.acme.pk)
        self.assertEqual(failures, [self.acme])

    def test_permission_object_and_configuration_errors(self):
        class Explicit(PermissionRequiredMixin, View):
            permission_required = VIEW
            return_403 = True
            permission_object = self.acme

            def get(self, request):
                return HttpResponse("ok")

        self.assertEqual(
            Explicit.as_view()(self.request(self.associate)).status_code, 200
        )
        self.assertEqual(
            Explicit.as_view()(self.request(self.outsider)).status_code, 403
        )

        class Unconfigured(PermissionRequiredMixin, View):
            pass

        with self.assertRaises(ImproperlyConfigured):
            Unconfigured.as_view()(self.request(self.associate))
        with self.assertWarns(DeprecationWarning):
            view = Explicit()
            view.permission_required = (perm for perm in [VIEW])
            self.assertEqual(view.get_required_permissions(), [VIEW])

    def test_async_views(self):
        class AsyncMatter(LoginRequiredMixin, PermissionRequiredMixin, View):
            login_url = LOGIN
            permission_required = VIEW
            return_403 = True
            permission_object = self.acme

            async def get(self, request):
                return HttpResponse("async ok")

        view = AsyncMatter.as_view()

        async def call(user):
            request = self.request(user)

            async def auser():
                return user

            request.auser = auser
            return await view(request)

        # async_to_sync keeps the ORM work on this thread and its connection.
        run = async_to_sync(call)
        self.assertEqual(run(self.associate).content, b"async ok")
        self.assertEqual(run(self.outsider).status_code, 403)
        self.assertEqual(run(AnonymousUser()).status_code, 302)

    def test_login_required_mixin(self):
        class Private(LoginRequiredMixin, View):
            login_url = LOGIN

            def get(self, request):
                return HttpResponse("private")

        self.assertEqual(
            Private.as_view()(self.request(self.associate)).content, b"private"
        )
        self.assertEqual(
            Private.as_view()(self.request(AnonymousUser())).status_code, 302
        )

    def test_list_mixin_filters_the_queryset(self):
        class Matters(PermissionListMixin, ListView):
            model = Matter
            permission_required = VIEW

        def listed(user, **attrs):
            view = Matters()
            view.request = self.request(user)
            for name, value in attrs.items():
                setattr(view, name, value)
            return list(view.get_queryset())

        self.assertEqual(listed(self.associate), [self.acme])
        self.assertEqual(listed(self.outsider), [])
        assign_perm("view_matter", self.team, self.merger)
        self.assertEqual(listed(self.partner), [self.merger])
        self.assertEqual(
            listed(
                self.partner, get_objects_for_user_extra_kwargs={"use_groups": False}
            ),
            [],
        )
        view = Matters()
        view.request = self.request(self.associate)
        with self.assertWarns(DeprecationWarning):
            kwargs = view.get_get_objects_for_user_kwargs(Matter.objects.all())
        self.assertEqual(kwargs["perms"], [VIEW])


class DecoratorTests(ViewCase):
    def test_object_lookup_from_view_arguments(self):
        @permission_required(VIEW, (Matter, "pk", "matter_id"), login_url=LOGIN)
        def view(request, matter_id):
            return HttpResponse("ok")

        self.assertEqual(
            view(self.request(self.associate), matter_id=self.acme.pk).status_code, 200
        )
        self.assertEqual(
            view(self.request(self.associate), matter_id=self.merger.pk).status_code,
            302,
        )
        with self.assertRaises(Http404):
            view(self.request(self.associate), matter_id=999999)

    def test_403_and_404_variants_with_string_and_queryset_lookups(self):
        @permission_required_or_403(VIEW, ("walls_testapp.Matter", "name", "name"))
        def by_name(request, name):
            return HttpResponse("ok")

        @permission_required_or_404(VIEW, (Matter.objects.all(), "pk", "pk"))
        def by_pk(request, pk):
            return HttpResponse("ok")

        self.assertEqual(
            by_name(self.request(self.associate), name="Acme v. Beta").status_code, 200
        )
        self.assertEqual(
            by_name(self.request(self.outsider), name="Acme v. Beta").status_code, 403
        )
        self.assertEqual(
            by_pk(self.request(self.outsider), pk=self.acme.pk).status_code, 404
        )

    def test_without_lookup_only_global_permissions_count(self):
        @permission_required_or_403(CHANGE, accept_global_perms=True)
        def view(request):
            return HttpResponse("ok")

        self.assertEqual(view(self.request(self.associate)).status_code, 403)
        assign_perm(CHANGE, self.associate)
        holder = type(self.associate).objects.get(pk=self.associate.pk)
        self.assertEqual(view(self.request(holder)).status_code, 200)

    def test_async_view(self):
        @permission_required_or_403(VIEW, (Matter, "pk", "pk"))
        async def view(request, pk):
            return HttpResponse("async ok")

        run = async_to_sync(view)
        self.assertEqual(
            run(self.request(self.associate), pk=self.acme.pk).content, b"async ok"
        )
        self.assertEqual(
            run(self.request(self.outsider), pk=self.acme.pk).status_code, 403
        )

    def test_bad_arguments(self):
        with self.assertRaises(WallsError):
            permission_required(["not", "a", "string"])
        cases = [
            ("not.a.model.path", "pk", "pk"),
            (object(), "pk", "pk"),
            (Matter, "pk"),
            (Matter, "pk", "missing_argument"),
        ]
        for lookup in cases:
            with self.subTest(lookup=lookup), self.assertRaises(WallsError):
                permission_required(VIEW, lookup)(lambda request, pk: None)(
                    self.request(self.associate), pk=self.acme.pk
                )

    @override_settings(
        WALLS_RENDER_403=True, WALLS_TEMPLATE_403="admin/walls/model/_field.html"
    )
    def test_rendered_denials(self):
        @permission_required_or_403(VIEW, (Matter, "pk", "pk"))
        def view(request, pk):
            return HttpResponse("ok")

        self.assertEqual(
            view(self.request(self.outsider), pk=self.acme.pk).status_code, 403
        )


class TemplateTagTests(ViewCase):
    def render(self, source, **context):
        context = Context(context)
        Template(source).render(context)
        return context

    def test_tag_stores_permissions_for_users_groups_and_visitors(self):
        for library in ("walls_tags", "guardian_tags"):
            source = (
                "{% load "
                + library
                + " %}{% get_obj_perms who for matter as 'perms' %}"
            )
            self.assertEqual(
                self.render(source, who=self.associate, matter=self.acme)["perms"],
                ["view_matter"],
            )
        assign_perm("change_matter", self.team, self.acme)
        source = '{% load walls_tags %}{% get_obj_perms who for matter as "perms" %}'
        self.assertEqual(
            self.render(source, who=self.team, matter=self.acme)["perms"],
            ["change_matter"],
        )
        self.assertEqual(
            self.render(source, who=AnonymousUser(), matter=self.acme)["perms"], []
        )
        self.assertNotIn("perms", self.render(source, who=self.associate, matter=None))
        checker = ObjectPermissionChecker(self.associate)
        source = (
            '{% load walls_tags %}{% get_obj_perms who for matter as "perms" checker %}'
        )
        self.assertEqual(
            self.render(source, who=self.associate, matter=self.acme, checker=checker)[
                "perms"
            ],
            ["view_matter"],
        )

    def test_tag_errors(self):
        with self.assertRaises(NotUserNorGroup):
            self.render(
                '{% load walls_tags %}{% get_obj_perms who for matter as "perms" %}',
                who="nobody",
                matter=self.acme,
            )
        for source in (
            "{% load walls_tags %}{% get_obj_perms who matter %}",
            "{% load walls_tags %}{% get_obj_perms who for matter as perms %}",
        ):
            with self.assertRaises(TemplateSyntaxError):
                Template(source)

"""Django admin integration.

``GuardedModelAdmin`` adds an "Object permissions" screen to a model's
change page, exactly like django-guardian's. Walls also registers admin
screens for ethical walls and the audit trail.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from django import VERSION, forms
from django.contrib import admin, messages
from django.contrib.admin.utils import unquote
from django.contrib.admin.widgets import FilteredSelectMultiple
from django.contrib.auth import get_user_model
from django.http import HttpRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from walls import audit
from walls.conf import settings as walls_settings
from walls.forms import GroupObjectPermissionsForm, UserObjectPermissionsForm
from walls.models import AuditEvent, Wall, WallObject, WallParty
from walls.shortcuts import (
    get_group_perms,
    get_groups_with_perms,
    get_objects_for_user,
    get_perms_for_model,
    get_user_perms,
    get_users_with_perms,
)
from walls.utils import get_group_model


def _object_perm(action: str) -> Any:
    def check(self: Any, request: HttpRequest, obj: Any = None) -> bool:
        opts = self.model._meta
        perm = f"{opts.app_label}.{action}_{opts.model_name}"
        user: Any = request.user
        return user.has_perm(perm) if obj is None else user.has_perm(perm, obj)

    return check


class GuardedInlineAdminMixin:
    """Make an inline honour object permissions on its parent object."""

    has_add_permission = _object_perm("add")
    has_view_permission = _object_perm("view")
    has_change_permission = _object_perm("change")
    has_delete_permission = _object_perm("delete")


class AdminUserObjectPermissionsForm(UserObjectPermissionsForm):
    def get_obj_perms_field_widget(self) -> Any:
        return FilteredSelectMultiple(_("Permissions"), False)


class AdminGroupObjectPermissionsForm(GroupObjectPermissionsForm):
    def get_obj_perms_field_widget(self) -> Any:
        return FilteredSelectMultiple(_("Permissions"), False)


class UserManage(forms.Form):
    user = forms.CharField(
        label=_("User identification"),
        max_length=200,
        error_messages={"does_not_exist": _("This user does not exist")},
        help_text=_("Enter a value compatible with User.USERNAME_FIELD"),
    )

    def clean_user(self) -> Any:
        user_model = get_user_model()
        username_field = getattr(user_model, "USERNAME_FIELD", "username")
        try:
            return user_model.objects.get(**{username_field: self.cleaned_data["user"]})
        except user_model.DoesNotExist:
            raise forms.ValidationError(
                self.fields["user"].error_messages["does_not_exist"]
            )


class GroupManage(forms.Form):
    group = forms.CharField(
        max_length=80, error_messages={"does_not_exist": _("This group does not exist")}
    )

    def clean_group(self) -> Any:
        group_model = get_group_model()
        try:
            return group_model.objects.get(name=self.cleaned_data["group"])
        except group_model.DoesNotExist:
            raise forms.ValidationError(
                self.fields["group"].error_messages["does_not_exist"]
            )


class GuardedModelAdminMixin:
    """Object-permission management for a ``ModelAdmin``.

    Besides the extra screens it can narrow the change list:

    ``user_can_access_owned_objects_only``
        show only objects whose ``user_owned_objects_field`` is the user.
    ``user_can_access_owned_by_group_objects_only``
        show only objects whose ``group_owned_objects_field`` is one of the
        user's groups.
    ``user_can_access_permitted_objects_only``
        show only objects on which the user holds ``permitted_objects_perms``.

    Superusers are never narrowed.
    """

    change_form_template: Any = "admin/walls/model/change_form.html"
    obj_perms_manage_template: str = "admin/walls/model/obj_perms_manage.html"
    obj_perms_manage_user_template: str = "admin/walls/model/obj_perms_manage_user.html"
    obj_perms_manage_group_template: str = (
        "admin/walls/model/obj_perms_manage_group.html"
    )
    user_can_access_owned_objects_only: bool = False
    user_owned_objects_field: str = "user"
    user_can_access_owned_by_group_objects_only: bool = False
    group_owned_objects_field: str = "group"
    user_can_access_permitted_objects_only: bool = False
    permitted_objects_perms: Sequence[str] | str = ()
    permitted_objects_any_perm: bool = True
    permitted_objects_accept_global_perms: bool = False
    include_object_permissions_urls: bool = True

    def get_queryset(self, request: HttpRequest) -> Any:
        qs = super().get_queryset(request)  # type: ignore[misc]
        user: Any = request.user
        if user.is_superuser:
            return qs
        if self.user_can_access_permitted_objects_only:
            perms = self.permitted_objects_perms
            qs = get_objects_for_user(
                user=user,
                perms=perms if isinstance(perms, str) else list(perms),
                klass=qs,
                any_perm=self.permitted_objects_any_perm,
                accept_global_perms=self.permitted_objects_accept_global_perms,
            )
        if self.user_can_access_owned_objects_only:
            qs = qs.filter(**{self.user_owned_objects_field: user})
        if self.user_can_access_owned_by_group_objects_only:
            qs = qs.filter(
                **{f"{self.group_owned_objects_field}__in": user.groups.all()}
            )
        return qs

    # ------------------------------------------------------------------ urls
    def get_urls(self) -> list:
        urls = super().get_urls()  # type: ignore[misc]
        if not self.include_object_permissions_urls:
            return urls
        view = self.admin_site.admin_view  # type: ignore[attr-defined]
        prefix = "%s_%s" % self._url_info()[1:]
        return [
            path(
                "<object_pk>/permissions/",
                view=view(self.obj_perms_manage_view),
                name=f"{prefix}_permissions",
            ),
            path(
                "<object_pk>/permissions/user-manage/<user_id>/",
                view=view(self.obj_perms_manage_user_view),
                name=f"{prefix}_permissions_manage_user",
            ),
            path(
                "<object_pk>/permissions/group-manage/<group_id>/",
                view=view(self.obj_perms_manage_group_view),
                name=f"{prefix}_permissions_manage_group",
            ),
        ] + urls

    def _url_info(self) -> tuple[str, str, str]:
        opts = self.model._meta  # type: ignore[attr-defined]
        return self.admin_site.name, opts.app_label, opts.model_name  # type: ignore[attr-defined]

    def _reverse(self, name: str, *args: Any) -> str:
        return reverse("%s:%s_%s_" % self._url_info() + name, args=args)

    def _index(self) -> Any:
        return redirect(reverse("admin:index", current_app=self.admin_site.name))  # type: ignore[attr-defined]

    # --------------------------------------------------------------- context
    def get_obj_perms_base_context(self, request: HttpRequest, obj: Any) -> dict:
        context = self.admin_site.each_context(request)  # type: ignore[attr-defined]
        opts = self.model._meta  # type: ignore[attr-defined]
        context.update(
            {
                "adminform": {"model_admin": self},
                "media": self.media,  # type: ignore[attr-defined]
                "object": obj,
                "app_label": opts.app_label,
                "opts": opts,
                "original": str(obj),
                "has_change_permission": self.has_change_permission(request, obj),  # type: ignore[attr-defined]
                "model_perms": get_perms_for_model(obj),
                "title": _("Object permissions"),
                # Django 6.1 renders admin breadcrumbs as an ordered list.
                "legacy_breadcrumbs": VERSION < (6, 1),
            }
        )
        return context

    # ----------------------------------------------------------------- views
    def obj_perms_manage_view(self, request: HttpRequest, object_pk: str) -> Any:
        """Overview: who holds which permission on the object."""
        if not self.has_change_permission(request, None):  # type: ignore[attr-defined]
            return self._index()
        obj = get_object_or_404(self.get_queryset(request), pk=unquote(object_pk))
        username_field = get_user_model().USERNAME_FIELD
        # The stored grants are listed as they are, so an administrator can
        # still see and edit the grants of somebody behind a wall.
        users_perms = dict(
            sorted(
                get_users_with_perms(
                    obj, attach_perms=True, with_group_users=False, respect_walls=False
                ).items(),
                key=lambda item: getattr(item[0], username_field),
            )
        )
        groups_perms = dict(
            sorted(
                get_groups_with_perms(obj, attach_perms=True).items(),
                key=lambda item: item[0].name,
            )
        )

        user_form_class = self.get_obj_perms_user_select_form(request)
        group_form_class = self.get_obj_perms_group_select_form(request)
        posted = request.method == "POST" and (
            "submit_manage_user" in request.POST
            or "submit_manage_group" in request.POST
        )
        user_form = user_form_class(request.POST if posted else None)
        group_form = group_form_class(request.POST if posted else None)
        if posted and "submit_manage_user" in request.POST and user_form.is_valid():
            return redirect(
                self._reverse(
                    "permissions_manage_user", obj.pk, user_form.cleaned_data["user"].pk
                )
            )
        if posted and "submit_manage_group" in request.POST and group_form.is_valid():
            return redirect(
                self._reverse(
                    "permissions_manage_group",
                    obj.pk,
                    group_form.cleaned_data["group"].id,
                )
            )

        context = self.get_obj_perms_base_context(request, obj)
        context.update(
            users_perms=users_perms,
            groups_perms=groups_perms,
            user_form=user_form,
            group_form=group_form,
        )
        request.current_app = self.admin_site.name  # type: ignore[attr-defined]
        return render(request, self.get_obj_perms_manage_template(), context)

    def _manage(
        self,
        request: HttpRequest,
        obj: Any,
        holder: Any,
        form_class: Any,
        url_name: str,
        template: str,
        extra: dict,
    ) -> Any:
        form = form_class(holder, obj, request.POST or None)
        if request.method == "POST" and form.is_valid():
            with audit.actor(request.user):
                form.save_obj_perms()
            messages.success(request, gettext("Permissions saved."))
            return redirect(self._reverse(url_name, obj.pk, holder.pk))
        context = self.get_obj_perms_base_context(request, obj)
        context.update(extra, form=form)
        request.current_app = self.admin_site.name  # type: ignore[attr-defined]
        return render(request, template, context)

    def obj_perms_manage_user_view(
        self, request: HttpRequest, object_pk: str, user_id: str
    ) -> Any:
        """Edit the permissions one user holds on the object."""
        if not self.has_change_permission(request, None):  # type: ignore[attr-defined]
            return self._index()
        user = get_object_or_404(get_user_model(), pk=user_id)
        obj = get_object_or_404(self.get_queryset(request), pk=object_pk)
        return self._manage(
            request,
            obj,
            user,
            self.get_obj_perms_manage_user_form(request),
            "permissions_manage_user",
            self.get_obj_perms_manage_user_template(),
            {"user_obj": user, "user_perms": get_user_perms(user, obj)},
        )

    def obj_perms_manage_group_view(
        self, request: HttpRequest, object_pk: str, group_id: str
    ) -> Any:
        """Edit the permissions one group holds on the object."""
        if not self.has_change_permission(request, None):  # type: ignore[attr-defined]
            return self._index()
        obj = get_object_or_404(self.get_queryset(request), pk=object_pk)
        group = get_object_or_404(get_group_model(), id=group_id)
        return self._manage(
            request,
            obj,
            group,
            self.get_obj_perms_manage_group_form(request),
            "permissions_manage_group",
            self.get_obj_perms_manage_group_template(),
            {"group_obj": group, "group_perms": get_group_perms(group, obj)},
        )

    # ----------------------------------------------------------------- hooks
    def get_obj_perms_manage_template(self) -> str:
        return self.obj_perms_manage_template

    def get_obj_perms_manage_user_template(self) -> str:
        return self.obj_perms_manage_user_template

    def get_obj_perms_manage_group_template(self) -> str:
        return self.obj_perms_manage_group_template

    def get_obj_perms_user_select_form(self, request: HttpRequest) -> Any:
        return UserManage

    def get_obj_perms_group_select_form(self, request: HttpRequest) -> Any:
        return GroupManage

    def get_obj_perms_manage_user_form(self, request: HttpRequest) -> Any:
        return AdminUserObjectPermissionsForm

    def get_obj_perms_manage_group_form(self, request: HttpRequest) -> Any:
        return AdminGroupObjectPermissionsForm


class ReinforcedGuardedModelAdminMixin(GuardedModelAdminMixin):
    """Additionally require the model permissions on the object-permission
    models themselves before showing or changing anybody's grants."""

    def _may(self, request: HttpRequest, *codenames: str) -> bool:
        user: Any = request.user
        return all(
            user.has_perm(f"walls.{codename}") or user.has_perm(f"guardian.{codename}")
            for codename in codenames
        )

    def obj_perms_manage_view(self, request: HttpRequest, object_pk: str) -> Any:
        # The overview shows users and groups together, so both are required.
        if not self._may(
            request, "view_userobjectpermission", "view_groupobjectpermission"
        ):
            return self._index()
        return super().obj_perms_manage_view(request, object_pk)

    def obj_perms_manage_user_view(
        self, request: HttpRequest, object_pk: str, user_id: str
    ) -> Any:
        if not self._may(request, "change_userobjectpermission"):
            return self._index()
        return super().obj_perms_manage_user_view(request, object_pk, user_id)

    def obj_perms_manage_group_view(
        self, request: HttpRequest, object_pk: str, group_id: str
    ) -> Any:
        if not self._may(request, "change_groupobjectpermission"):
            return self._index()
        return super().obj_perms_manage_group_view(request, object_pk, group_id)


class GuardedModelAdmin(GuardedModelAdminMixin, admin.ModelAdmin):
    """``ModelAdmin`` with an "Object permissions" screen."""


class ReinforcedGuardedModelAdmin(ReinforcedGuardedModelAdminMixin, admin.ModelAdmin):
    """``GuardedModelAdmin`` with the stricter access rules."""


# ----------------------------------------------------------- ethical walls
class WallPartyInline(admin.TabularInline):
    model = WallParty
    extra = 0
    raw_id_fields = ("user", "group")
    fields = ("user", "group", "note", "added_by", "added_at")
    readonly_fields = ("added_by", "added_at")


class WallObjectInline(admin.TabularInline):
    model = WallObject
    extra = 0
    fields = ("content_type", "object_pk", "added_at")
    readonly_fields = ("added_at",)


@admin.register(Wall)
class WallAdmin(admin.ModelAdmin):
    list_display = ("name", "kind", "reference", "is_active", "starts_at", "expires_at")
    list_filter = ("kind", "is_active")
    search_fields = ("name", "reference", "reason")
    filter_horizontal = ("permissions",)
    readonly_fields = ("created_by", "created_at", "updated_at")
    inlines = (WallPartyInline, WallObjectInline)
    change_list_template = "admin/walls/wall/change_list.html"

    def changelist_view(self, request: HttpRequest, extra_context: Any = None) -> Any:
        extra_context = {
            **(extra_context or {}),
            "walls_enforced": walls_settings.ENFORCE_WALLS,
        }
        return super().changelist_view(request, extra_context)

    def _audited(self, request: HttpRequest, method: Any, *args: Any) -> Any:
        with audit.actor(request.user):
            return method(*args)

    def save_model(
        self, request: HttpRequest, obj: Any, form: Any, change: bool
    ) -> None:
        if not change and obj.created_by_id is None:
            obj.created_by = request.user
        self._audited(request, super().save_model, request, obj, form, change)

    def save_related(
        self, request: HttpRequest, form: Any, formsets: Any, change: bool
    ) -> None:
        self._audited(request, super().save_related, request, form, formsets, change)

    def save_formset(
        self, request: HttpRequest, form: Any, formset: Any, change: bool
    ) -> None:
        if formset.model is WallParty:
            for party in formset.save(commit=False):
                if party.pk is None and party.added_by_id is None:
                    party.added_by = request.user
        self._audited(request, super().save_formset, request, form, formset, change)

    def delete_model(self, request: HttpRequest, obj: Any) -> None:
        self._audited(request, super().delete_model, request, obj)

    def delete_queryset(self, request: HttpRequest, queryset: Any) -> None:
        self._audited(request, super().delete_queryset, request, queryset)


@admin.register(AuditEvent)
class AuditEventAdmin(admin.ModelAdmin):
    """Read-only view of the audit trail."""

    list_display = (
        "created_at",
        "action",
        "actor_repr",
        "wall_name",
        "principal_repr",
        "permission",
        "content_type",
        "object_pk",
    )
    list_filter = ("action", "content_type")
    search_fields = ("actor_repr", "wall_name", "principal_repr", "object_pk")
    date_hierarchy = "created_at"

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False

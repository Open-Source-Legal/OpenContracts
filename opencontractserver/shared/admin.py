"""Walls admin rules and forms, with the shared grant-write lifetime."""

from django.contrib import admin
from walls.admin import (
    AdminGroupObjectPermissionsForm,
    AdminUserObjectPermissionsForm,
)
from walls.admin import AuditEventAdmin as WallsAuditEventAdmin
from walls.admin import GuardedModelAdmin as WallsGuardedModelAdmin
from walls.forms import BaseObjectPermissionsForm
from walls.models import AuditEvent

from opencontractserver.constants.permissioning import AUDIT_ACTIONS
from opencontractserver.shared.grant_cache import permission_grant_change
from opencontractserver.shared.services.authorization.roles import site_admin


class SuperusersOnly:
    """For a page of the admin site that no permission opens to other staff."""

    def _is_superuser(self, request, obj=None):
        return site_admin(request.user)

    has_module_permission = has_view_permission = has_add_permission = _is_superuser
    has_change_permission = has_delete_permission = _is_superuser


class _ObjectPermissionsForm(BaseObjectPermissionsForm):
    def save_obj_perms(self):
        with permission_grant_change(self.obj):
            super().save_obj_perms()


class _UserPermissionsForm(_ObjectPermissionsForm, AdminUserObjectPermissionsForm):
    pass


class _GroupPermissionsForm(_ObjectPermissionsForm, AdminGroupObjectPermissionsForm):
    pass


class GuardedModelAdmin(WallsGuardedModelAdmin):
    """Keep Walls admission, querysets, choices and widgets at their owner.

    For models that take grants (``policies.takes_grants``). On any other the page
    for them would promise something that no rule reads.
    """

    # Shown at the creator of an existing row: what goes when it changes.
    creator_help = ""

    def get_form(self, request, obj=None, change=False, **kwargs):
        if change and self.creator_help:
            kwargs["help_texts"] = {"creator": self.creator_help}
        return super().get_form(request, obj, change=change, **kwargs)

    def get_obj_perms_manage_user_form(self, request):
        return _UserPermissionsForm

    def get_obj_perms_manage_group_form(self, request):
        return _GroupPermissionsForm


class _AuditActionFilter(admin.SimpleListFilter):
    title = "action"
    parameter_name = "action"

    def lookups(self, request, model_admin):
        return [*AuditEvent.Action.choices, *AUDIT_ACTIONS.items()]

    def queryset(self, request, queryset):
        return queryset.filter(action=self.value()) if self.value() else queryset


class AuditEventAdmin(WallsAuditEventAdmin):
    """The audit trail, with what this application adds to it (``AUDIT_ACTIONS``)."""

    def get_list_display(self, request):
        return [*super().get_list_display(request), "via", "token", "reason"]

    def get_list_filter(self, request):
        return [_AuditActionFilter, "content_type"]

    @admin.display(description="way in")
    def via(self, event):
        return event.detail.get("via", "")

    @admin.display(description="worker token")
    def token(self, event):
        if "token_id" not in event.detail:
            return ""
        prefix, issuer = event.detail["token"], event.detail.get("issued_by")
        return f"{prefix}… from {issuer}" if issuer else f"{prefix}…"

    @admin.display(description="reason")
    def reason(self, event):
        return event.detail.get("reason", "")

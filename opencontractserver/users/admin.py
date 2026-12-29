from django.contrib import admin
from django.contrib.auth import admin as auth_admin
from django.contrib.auth import get_user_model
from django.utils.translation import gettext_lazy as _
from walls.models import AuditEvent

from opencontractserver.shared.admin import AuditEventAdmin, GuardedModelAdmin
from opencontractserver.shared.services.authorization.roles import (
    may_do_more,
    site_admin,
)
from opencontractserver.users.forms import UserChangeForm, UserCreationForm
from opencontractserver.users.models import Assignment, UserExport, UserImport

User = get_user_model()

admin.site.unregister(AuditEvent)
admin.site.register(AuditEvent, AuditEventAdmin)


@admin.register(User)
class UserAdmin(auth_admin.UserAdmin):
    """Superusers edit rights. Other staff manage the accounts that may do no more than
    they may themselves, passwords included."""

    open_new_window = True
    only_superusers_change = ("is_superuser", "groups", "user_permissions")

    form = UserChangeForm
    add_form = UserCreationForm

    fieldsets = (
        (None, {"fields": ("username", "password")}),
        (_("Personal info"), {"fields": ("name", "email")}),
        (
            _("Permissions"),
            {
                "fields": (
                    "is_active",
                    "is_staff",
                    "is_superuser",
                    "is_usage_capped",
                    "groups",
                    "user_permissions",
                ),
            },
        ),
        (_("Important dates"), {"fields": ("last_login", "date_joined")}),
    )
    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": ("username", "password1", "password2"),
            },
        ),
    )
    list_display = ["username", "name", "is_superuser"]
    search_fields = ["name"]

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if site_admin(request.user):
            return fields
        return (*fields, *self.only_superusers_change)

    def has_change_permission(self, request, obj=None):
        allowed = super().has_change_permission(request, obj)
        return allowed and not (obj and may_do_more(obj, request.user))

    def has_delete_permission(self, request, obj=None):
        allowed = super().has_delete_permission(request, obj)
        return allowed and not (obj and may_do_more(obj, request.user))


@admin.register(UserImport)
class ImportAdmin(admin.ModelAdmin):
    list_display = ["id", "name", "created", "started", "finished", "errors"]


@admin.register(UserExport)
class ExportAdmin(GuardedModelAdmin):
    list_display = ["id", "name", "created", "started", "finished", "errors"]


@admin.register(Assignment)
class AssignmentAdmin(admin.ModelAdmin):
    list_display = ["id", "document", "corpus", "assignor", "assignee"]

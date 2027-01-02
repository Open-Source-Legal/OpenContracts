from django.contrib import admin
from django.contrib.auth import admin as auth_admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.utils.translation import gettext_lazy as _
from django_celery_beat import admin as beat
from django_celery_beat.models import (
    ClockedSchedule,
    CrontabSchedule,
    IntervalSchedule,
    PeriodicTask,
    SolarSchedule,
)
from rest_framework.authtoken.admin import TokenAdmin
from rest_framework.authtoken.models import TokenProxy
from walls.models import AuditEvent

from opencontractserver.shared.admin import (
    AuditEventAdmin,
    GuardedModelAdmin,
    SuperusersOnly,
)
from opencontractserver.shared.services.authorization.roles import site_admin
from opencontractserver.users.forms import UserChangeForm, UserCreationForm
from opencontractserver.users.models import Assignment, UserExport, UserImport
from opencontractserver.users.services.user_service import UserService

User = get_user_model()

# Replaced by the ones below.
admin.site.unregister([AuditEvent, Group, TokenProxy])
admin.site.register(AuditEvent, AuditEventAdmin)


@admin.register(Group)
class GroupAdmin(SuperusersOnly, auth_admin.GroupAdmin):
    """A group hands its permissions to everybody in it."""


@admin.register(TokenProxy)
class ApiTokenAdmin(SuperusersOnly, TokenAdmin):
    """An API token signs in as its account, and the list shows the tokens."""


# A periodic task runs any task of the installation, with any arguments.
for model, page in (
    (PeriodicTask, beat.PeriodicTaskAdmin),
    (ClockedSchedule, beat.ClockedScheduleAdmin),
    (CrontabSchedule, beat.CrontabScheduleAdmin),
    (IntervalSchedule, beat.IntervalScheduleAdmin),
    (SolarSchedule, beat.SolarScheduleAdmin),
):
    admin.site.unregister(model)
    admin.site.register(model, type(page.__name__, (SuperusersOnly, page), {}))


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
        return allowed and not (obj and UserService.may_do_more(obj, request.user))

    def has_delete_permission(self, request, obj=None):
        allowed = super().has_delete_permission(request, obj)
        return allowed and not (obj and UserService.may_do_more(obj, request.user))


@admin.register(UserImport)
class ImportAdmin(admin.ModelAdmin):
    list_display = ["id", "name", "created", "started", "finished", "errors"]


@admin.register(UserExport)
class ExportAdmin(GuardedModelAdmin):
    list_display = ["id", "name", "created", "started", "finished", "errors"]


@admin.register(Assignment)
class AssignmentAdmin(admin.ModelAdmin):
    list_display = ["id", "document", "corpus", "assignor", "assignee"]

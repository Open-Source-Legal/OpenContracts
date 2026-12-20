from django.contrib import admin

from walls.admin import GuardedModelAdmin
from walls.testapp.models import Matter


@admin.register(Matter)
class MatterAdmin(GuardedModelAdmin):
    list_display = ("name",)

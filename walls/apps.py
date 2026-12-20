from __future__ import annotations

from django.apps import AppConfig
from django.db.models.signals import post_delete, post_migrate, post_save


class WallsConfig(AppConfig):
    name = "walls"
    verbose_name = "Walls"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        from django.contrib.auth.models import Permission
        from django.contrib.contenttypes.models import ContentType

        from . import checks  # noqa: F401
        from . import monkey_patch_group, monkey_patch_user, registry, signals
        from .conf import settings as walls_settings
        from .management import create_anonymous_user
        from .shortcuts import clear_ct_cache

        walls_settings.check_configuration()

        # Lookup caches must never outlive the rows they describe.
        post_migrate.connect(clear_ct_cache)
        post_migrate.connect(registry.clear)
        for model in (Permission, ContentType):
            post_save.connect(registry.clear, sender=model)
            post_delete.connect(registry.clear, sender=model)

        if walls_settings.ANONYMOUS_USER_NAME is not None:
            post_migrate.connect(
                create_anonymous_user,
                sender=self,
                dispatch_uid="walls.management.create_anonymous_user",
            )

        signals.connect()

        if walls_settings.MONKEY_PATCH_GROUP:
            monkey_patch_group()
        if walls_settings.MONKEY_PATCH_USER:
            monkey_patch_user()

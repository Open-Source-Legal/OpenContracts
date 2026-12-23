from django.apps import AppConfig


class LiteConfig(AppConfig):
    """Management commands and URL config for the lite run profile.

    Installed only by ``config.settings.lite``.
    """

    name = "opencontractserver.lite"
    verbose_name = "Lite run profile"

    def ready(self) -> None:
        from opencontractserver.lite import checks  # noqa: F401

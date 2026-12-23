"""System checks of the lite run profile; ``run_lite`` does not start on an error."""

import sqlite3

from django.conf import settings
from django.core.checks import Error, register

from opencontractserver.constants.lite import LITE_WALLS_MIN_SQLITE_VERSION


@register()
def check_sqlite_can_enforce_walls(app_configs, **kwargs) -> list[Error]:
    """Ethical walls nest permission subqueries deeper than an old SQLite parses.

    Those queries fail ("parser stack overflow") rather than leak, but that
    takes most pages down with them.
    """
    if (
        not settings.WALLS_ENFORCE_WALLS
        or sqlite3.sqlite_version_info >= LITE_WALLS_MIN_SQLITE_VERSION
    ):
        return []
    required = ".".join(map(str, LITE_WALLS_MIN_SQLITE_VERSION))
    return [
        Error(
            f"Ethical walls need SQLite {required} or newer; this Python uses "
            f"{sqlite3.sqlite_version}.",
            hint="Use a Python linked to a newer SQLite, the lite container "
            "image, or unset WALLS_ENFORCE_WALLS.",
            id="opencontracts_lite.E001",
        )
    ]

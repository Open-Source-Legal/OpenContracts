"""Tests that need the lite profile's SQLite backend.

Run them (and the curated modules of the main suite) with::

    pytest --ds=config.settings.lite opencontractserver/tests/lite ...

Under the default PostgreSQL settings every test here is skipped.
"""

import pytest
from django.db import connection

requires_sqlite = pytest.mark.skipif(
    connection.vendor != "sqlite",
    reason="needs the lite profile (--ds=config.settings.lite)",
)

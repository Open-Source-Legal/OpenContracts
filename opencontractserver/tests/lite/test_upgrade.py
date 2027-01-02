"""An older lite database, upgraded, ends up like a new one.

A new database is built from the models and never runs a migration, so nothing
else in the suite notices a migration that SQLite cannot run. An existing
installation would.
"""

import json
import re
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

from opencontractserver.constants.lite import LITE_DATABASE_FILENAME
from opencontractserver.tests.lite import requires_sqlite
from opencontractserver.tests.lite.test_bootstrap import (
    REPO_ROOT,
    lite_environment,
    run_manage,
)

pytestmark = requires_sqlite

# Django derives the last part of a generated index name from the columns in the
# order they were added.
_NAME_HASH = re.compile(r"_[0-9a-f]{8}(?=_|\b)")


class LiteUpgradeTests(SimpleTestCase):
    maxDiff = None

    def _schema(self, data_dir: Path) -> dict[str, set]:
        """Every table's columns, and what each index and trigger is on."""
        schema: dict[str, set] = {}
        db = sqlite3.connect(data_dir / LITE_DATABASE_FILENAME)
        try:
            objects = db.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_master "
                "WHERE name NOT LIKE 'sqlite_%'"
            ).fetchall()
            for kind, name, table, sql in objects:
                if kind == "table":
                    schema[name] = {
                        (column, declared.lower(), required, primary)
                        for _, column, declared, required, _, primary in db.execute(
                            f'PRAGMA table_info("{name}")'
                        )
                    }
                else:
                    schema.setdefault(f"{table} {kind}", set()).add(
                        _NAME_HASH.sub("", sql or name)
                    )
        finally:
            db.close()
        return schema

    def test_a_database_from_the_first_release_upgrades(self):
        with tempfile.TemporaryDirectory() as root:
            old, new = Path(root) / "old", Path(root) / "new"
            old.mkdir()
            created = subprocess.run(
                [sys.executable, "-m", "opencontractserver.tests.lite.baseline"],
                cwd=REPO_ROOT,
                env=lite_environment(old),
                capture_output=True,
                text=True,
            )
            self.assertEqual(created.returncode, 0, created.stderr[-3000:])

            upgraded = run_manage(old, "lite_bootstrap")
            self.assertEqual(
                upgraded.returncode,
                0,
                "A migration does not run on SQLite. Use the primitives in "
                "shared/db_portability.py (PostgresRunSQL for raw SQL).\n"
                + upgraded.stderr[-3000:],
            )
            self.assertIn("Lite database is up to date.", upgraded.stdout)

            # The data migrations worked on the rows that were there.
            db = sqlite3.connect(old / LITE_DATABASE_FILENAME)
            try:
                corpus_id, searched = db.execute(
                    "SELECT corpus_id, searched_corpus_ids FROM research_researchreport"
                ).fetchone()
                self.assertEqual(json.loads(searched), [corpus_id])
                (deleted,) = db.execute(
                    "SELECT deleted_at FROM conversations_conversation "
                    "WHERE conversation_type = 'chat'"
                ).fetchone()
                self.assertIsNotNone(deleted)
                counts = db.execute(
                    "SELECT upvote_count, downvote_count "
                    "FROM conversations_conversation "
                    "WHERE conversation_type = 'thread'"
                ).fetchone()
                self.assertEqual(counts, (0, 1))
            finally:
                db.close()

            self.assertEqual(run_manage(new, "lite_bootstrap").returncode, 0)
            self.assertEqual(self._schema(old), self._schema(new))

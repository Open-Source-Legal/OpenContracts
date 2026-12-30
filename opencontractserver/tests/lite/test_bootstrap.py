"""``manage.py lite_bootstrap`` against a real, empty data directory."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

from django.conf import settings
from django.db.migrations.loader import MigrationLoader
from django.test import SimpleTestCase

from opencontractserver.constants.lite import (
    LITE_DATABASE_FILENAME,
    LITE_SECRET_KEY_FILENAME,
)
from opencontractserver.tests.lite import requires_sqlite

pytestmark = requires_sqlite

REPO_ROOT = Path(settings.ROOT_DIR)
_BOOTSTRAP_TIMEOUT_SECONDS = 300


def lite_environment(data_dir: Path, **env: str) -> dict[str, str]:
    """This process's environment, for a lite process on its own data directory."""
    environment = {
        **os.environ,
        "DJANGO_SETTINGS_MODULE": "config.settings.lite",
        "OC_LITE_DATA_DIR": str(data_dir),
    }
    for inherited in (
        "DATABASE_URL",
        "DJANGO_SECRET_KEY",
        "LITE_MAP_TILES",
        "LITE_TASK_MODE",
        "OC_LITE_DATABASE",
        "TELEMETRY_ENABLED",
    ):
        environment.pop(inherited, None)
    return {**environment, **env}


def run_manage(data_dir: Path, *args: str, **env: str) -> subprocess.CompletedProcess:
    """Run a management command in a fresh process on its own data directory."""
    return subprocess.run(
        [sys.executable, "manage.py", *args],
        cwd=REPO_ROOT,
        env=lite_environment(data_dir, **env),
        capture_output=True,
        text=True,
        timeout=_BOOTSTRAP_TIMEOUT_SECONDS,
    )


class LiteTelemetryTests(SimpleTestCase):
    def test_usage_statistics_are_sent_only_when_asked_for(self):
        chosen: dict[str, str]
        for chosen, expected in (
            ({}, "False"),
            ({"TELEMETRY_ENABLED": "true"}, "True"),
        ):
            with self.subTest(chosen), tempfile.TemporaryDirectory() as data_dir:
                completed = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        "from config.settings import lite; print(lite.TELEMETRY_ENABLED)",
                    ],
                    cwd=REPO_ROOT,
                    env=lite_environment(Path(data_dir), **chosen),
                    capture_output=True,
                    text=True,
                    timeout=_BOOTSTRAP_TIMEOUT_SECONDS,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertEqual(completed.stdout.splitlines()[-1], expected)


class LiteMapTilesTests(SimpleTestCase):
    def test_the_policy_names_openstreetmap_only_while_tiles_are_on(self):
        """So that nothing in the page can fetch them once they are off."""
        chosen: dict[str, str]
        for chosen, expected in (({}, True), ({"LITE_MAP_TILES": "false"}, False)):
            with self.subTest(chosen), tempfile.TemporaryDirectory() as data_dir:
                completed = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        "from config.settings import lite; print(lite.SECURE_CSP_DIRECTIVES)",
                    ],
                    cwd=REPO_ROOT,
                    env=lite_environment(Path(data_dir), **chosen),
                    capture_output=True,
                    text=True,
                    timeout=_BOOTSTRAP_TIMEOUT_SECONDS,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                policy = completed.stdout.splitlines()[-1]
                self.assertIn("img-src", policy)
                self.assertEqual("openstreetmap" in policy, expected)


class LitePathSettingsTests(SimpleTestCase):
    def test_relative_paths_do_not_depend_on_the_working_directory(self):
        """``run_lite`` changes into the data directory after reading them."""
        names = (
            "LOCAL_EMBEDDER_CACHE_DIR",
            "LOCAL_EMBEDDER_BUNDLED_DIR",
            "AUTHORITY_PACK_INSTALL_DIR",
            "AUTHORITY_PACK_CACHE_DIR",
            "AUTHORITY_PACK_PATHS",
            "AUTHORITY_PACK_ROOTS",
        )
        script = (
            "import json, os; from config.settings import lite; "
            f"print(json.dumps([getattr(lite, name) for name in {names!r}]"
            " + [os.environ['NLTK_DATA']]))"
        )
        with tempfile.TemporaryDirectory() as data_dir:
            completed = subprocess.run(
                [sys.executable, "-c", script],
                cwd=REPO_ROOT,
                env=lite_environment(
                    Path(data_dir),
                    NLTK_DATA=os.pathsep.join(["nltk", "more-nltk"]),
                    **{name: "relative" for name in names},
                ),
                capture_output=True,
                text=True,
                timeout=_BOOTSTRAP_TIMEOUT_SECONDS,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        relative = str(REPO_ROOT / "relative")
        self.assertEqual(
            json.loads(completed.stdout.splitlines()[-1]),
            [relative] * 4
            + [[relative]] * 2
            + [os.pathsep.join(str(REPO_ROOT / n) for n in ("nltk", "more-nltk"))],
        )


class LiteBootstrapTests(SimpleTestCase):
    _tmp: tempfile.TemporaryDirectory
    data_dir: Path
    first_run: subprocess.CompletedProcess
    db: sqlite3.Connection

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.data_dir = Path(cls._tmp.name)
        cls.first_run = run_manage(
            cls.data_dir,
            "lite_bootstrap",
            DJANGO_SUPERUSER_USERNAME="admin",
            DJANGO_SUPERUSER_EMAIL="admin@example.com",
            DJANGO_SUPERUSER_PASSWORD="bootstrap-test-pass",
        )
        cls.db = sqlite3.connect(cls.data_dir / LITE_DATABASE_FILENAME)
        cls.addClassCleanup(cls.db.close)

    def scalar(self, sql: str, *params):
        return self.db.execute(sql, params).fetchone()[0]

    def test_creates_the_database_and_reports_it(self):
        self.assertEqual(self.first_run.returncode, 0, self.first_run.stderr[-2000:])
        self.assertIn("Lite database created.", self.first_run.stdout)

    def test_every_migration_on_disk_is_recorded_as_applied(self):
        on_disk = len(MigrationLoader(None).disk_migrations)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM django_migrations"), on_disk)

    def test_secret_key_is_generated_once_and_private(self):
        key_file = self.data_dir / LITE_SECRET_KEY_FILENAME
        self.assertGreaterEqual(len(key_file.read_text().strip()), 50)
        self.assertEqual(key_file.stat().st_mode & 0o077, 0)

    def test_seed_rows_match_a_migrated_database(self):
        self.assertEqual(
            self.scalar("SELECT name FROM auth_group"),
            settings.DEFAULT_PERMISSIONS_GROUP,
        )
        # users.0002's permission grants run before the permissions exist.
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM auth_group_permissions"), 0)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM users_installation"), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM badges_badge"), 9)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM corpuses_corpuscategory"), 4)
        self.assertGreater(
            self.scalar("SELECT COUNT(*) FROM annotations_authoritykeyequivalence"), 0
        )
        self.assertGreater(
            self.scalar("SELECT COUNT(*) FROM annotations_authoritynamespace"), 0
        )
        self.assertGreater(self.scalar("SELECT COUNT(*) FROM auth_permission"), 500)

    def test_superuser_and_what_migrations_seed_for_one(self):
        users = dict(
            self.db.execute("SELECT username, is_superuser FROM users_user").fetchall()
        )
        self.assertEqual(users, {"system": 0, "admin": 1, "Anonymous": 0})
        # Slugs come from User.save(), which historical models skip.
        self.assertEqual(
            self.scalar(
                "SELECT COUNT(*) FROM users_user WHERE slug IS NULL OR slug = ''"
            ),
            0,
        )
        self.assertEqual(
            self.scalar(
                "SELECT COUNT(*) FROM corpuses_corpus c JOIN users_user u "
                "ON u.id = c.creator_id WHERE c.is_personal AND u.username = 'admin'"
            ),
            1,
        )
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM corpuses_corpus"), 1)
        self.assertGreater(
            self.scalar("SELECT COUNT(*) FROM agents_agentconfiguration"), 0
        )
        self.assertEqual(
            self.scalar(
                "SELECT COUNT(*) FROM agents_agentconfiguration WHERE slug IS NULL OR slug = ''"
            ),
            0,
        )
        self.assertGreater(
            self.scalar("SELECT COUNT(*) FROM corpuses_corpusactiontemplate"), 0
        )
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM annotations_labelset"), 1)

    def test_the_personal_corpus_has_an_address(self):
        """Also in a database from v4.0.0, which was created without a slug."""
        slug = "SELECT slug FROM corpuses_corpus WHERE is_personal"
        self.assertEqual(self.scalar(slug), "My-Documents")

        self.db.execute("UPDATE corpuses_corpus SET slug = NULL WHERE is_personal")
        self.db.commit()
        restarted = run_manage(self.data_dir, "lite_bootstrap")
        self.assertEqual(restarted.returncode, 0, restarted.stderr[-2000:])
        self.assertEqual(self.scalar(slug), "My-Documents")

    def test_sqlite_is_configured_for_concurrent_use(self):
        self.assertEqual(self.scalar("PRAGMA journal_mode"), "wal")

    def test_schema_keeps_postgres_only_columns_usable(self):
        columns = {
            row[1]: row[2].lower()
            for row in self.db.execute("PRAGMA table_info(annotations_embedding)")
        }
        self.assertEqual(columns["vector_384"], "blob")
        annotation = {
            row[1]: row[2].lower()
            for row in self.db.execute("PRAGMA table_info(annotations_annotation)")
        }
        self.assertEqual(annotation["content_modalities"], "text")
        self.assertEqual(annotation["search_vector"], "text")

    def test_one_corpus_per_document_triggers_are_installed(self):
        triggers = {
            name
            for (name,) in self.db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger'"
            )
        }
        self.assertLessEqual(
            {"one_corpus_per_document_insert", "one_corpus_per_document_update"},
            triggers,
        )

    def test_second_run_migrates_instead_of_recreating(self):
        users_before = self.scalar("SELECT COUNT(*) FROM users_user")
        second = run_manage(self.data_dir, "lite_bootstrap")
        self.assertEqual(second.returncode, 0, second.stderr[-2000:])
        self.assertIn("Lite database is up to date.", second.stdout)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM users_user"), users_before)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM badges_badge"), 9)

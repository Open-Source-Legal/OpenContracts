"""The lite profile's bootstrap, seeds and commands, run in-process.

These run in the main suite: the schema bootstrap targets a scratch SQLite
database registered next to the suite's own, and the seed runner is exercised
against the suite's database (its steps are plain ORM calls).
``opencontractserver/tests/lite`` repeats the bootstrap as a real subprocess.
"""

from __future__ import annotations

import io
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.db import connection, connections
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from django.db.utils import ConnectionHandler
from django.test import SimpleTestCase, TestCase, override_settings

from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.annotations.models import LabelSet
from opencontractserver.badges.models import Badge
from opencontractserver.corpuses.models import CorpusActionTemplate, CorpusCategory
from opencontractserver.lite import bootstrap, seeds
from opencontractserver.lite.apps import LiteConfig
from opencontractserver.lite.db.schema import DatabaseSchemaEditor, _is_postgres_only
from opencontractserver.lite.management.commands import lite_bootstrap, run_lite
from opencontractserver.users.models import Installation
from opencontractserver.worker_uploads import upload_recovery

SCRATCH = "lite_scratch"


class LiteBootstrapOnScratchDatabaseTests(SimpleTestCase):
    """``bootstrap_database`` against a real SQLite file, in this process."""

    databases = {"default", SCRATCH}
    _tmp: tempfile.TemporaryDirectory
    created: bool
    seed_calls: list

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        # A fully-defaulted settings dict for one more database, registered on
        # the process-wide handler so ``connections[SCRATCH]`` resolves.
        connections.settings[SCRATCH] = ConnectionHandler(
            {
                "default": {
                    "ENGINE": "opencontractserver.lite.db",
                    "NAME": str(Path(cls._tmp.name) / "scratch.sqlite3"),
                }
            }
        ).settings["default"]
        super().setUpClass()
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.addClassCleanup(cls._unregister)
        # The seed steps write through the default alias; they are covered by
        # LiteSeedTests against the suite's own database.
        with mock.patch.object(bootstrap, "run_seeds") as run_seeds:
            cls.created = bootstrap.bootstrap_database(SCRATCH)
        cls.seed_calls = run_seeds.call_args_list

    @classmethod
    def _unregister(cls):
        connections[SCRATCH].close()
        del connections.settings[SCRATCH]
        delattr(getattr(connections, "_connections"), SCRATCH)

    def scalar(self, sql):
        with connections[SCRATCH].cursor() as cursor:
            cursor.execute(sql)
            return cursor.fetchone()[0]

    def test_fresh_database_is_reported_as_created_and_seeded_once(self):
        self.assertTrue(self.created)
        self.assertEqual(self.seed_calls, [mock.call(SCRATCH)])

    def test_schema_comes_from_the_models(self):
        tables = set(connections[SCRATCH].introspection.table_names())
        self.assertLessEqual(
            {
                "annotations_embedding",
                "annotations_annotation",
                "documents_documentpath",
                "users_user",
                "django_migrations",
            },
            tables,
        )
        columns = {
            column.name
            for column in connections[SCRATCH].introspection.get_table_description(
                connections[SCRATCH].cursor(), "annotations_embedding"
            )
        }
        self.assertIn("vector_384", columns)

    def test_every_migration_is_recorded_without_being_run(self):
        applied = MigrationRecorder(connections[SCRATCH]).applied_migrations()
        self.assertEqual(set(applied), set(MigrationLoader(None).disk_migrations))

    def test_post_migrate_ran_on_the_scratch_database(self):
        self.assertGreater(self.scalar("SELECT COUNT(*) FROM auth_permission"), 500)
        self.assertGreater(self.scalar("SELECT COUNT(*) FROM django_content_type"), 100)
        # Django Walls' handler is only connected by importing its management
        # module, which ``migrate`` does and ``emit_post_migrate_signal`` does not.
        self.assertEqual(
            self.scalar(
                "SELECT COUNT(*) FROM users_user WHERE username = "
                f"'{settings.ANONYMOUS_USER_NAME}'"
            ),
            1,
        )

    def test_one_corpus_per_document_triggers_exist(self):
        self.assertEqual(
            self.scalar(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'trigger' "
                "AND name LIKE 'one_corpus_per_document_%'"
            ),
            2,
        )

    def test_existing_database_is_migrated_not_recreated(self):
        with mock.patch.object(bootstrap, "run_seeds") as run_seeds, mock.patch.object(
            bootstrap, "call_command"
        ) as migrate:
            created = bootstrap.bootstrap_database(SCRATCH)
        self.assertFalse(created)
        run_seeds.assert_not_called()
        migrate.assert_called_once_with(
            "migrate", database=SCRATCH, interactive=False, verbosity=0
        )

    def test_interrupted_bootstrap_resumes_without_recreating_tables(self):
        """Tables exist but no migration is recorded: only the missing work runs."""
        recorder = MigrationRecorder(connections[SCRATCH])
        recorded = list(recorder.migration_qs.values_list("app", "name"))
        recorder.flush()
        try:
            with mock.patch.object(bootstrap, "run_seeds"):
                self.assertTrue(bootstrap.bootstrap_database(SCRATCH))
            self.assertEqual(
                set(recorder.applied_migrations()), set(map(tuple, recorded))
            )
        finally:
            for app, name in recorded:
                if (app, name) not in recorder.applied_migrations():
                    recorder.record_applied(app, name)


class LiteBootstrapGuardTests(TestCase):
    def test_refuses_a_database_that_is_not_sqlite(self):
        if connection.vendor == "sqlite":
            self.skipTest("the suite itself is on SQLite")
        with self.assertRaisesMessage(RuntimeError, "targets SQLite"):
            bootstrap.bootstrap_database()


class LiteSeedTests(TestCase):
    """The seed runner re-executes data migrations' steps on the live schema."""

    def test_seeds_create_the_default_rows_and_are_idempotent(self):
        seeds.run_seeds()
        first = self._snapshot()
        seeds.run_seeds()
        self.assertEqual(self._snapshot(), first)

        self.assertTrue(
            Group.objects.filter(name=settings.DEFAULT_PERMISSIONS_GROUP).exists()
        )
        self.assertEqual(first["badges"], 9)
        self.assertEqual(first["categories"], 4)
        self.assertEqual(first["installations"], 1)
        system = get_user_model().objects.get(username="system")
        self.assertFalse(system.is_active)
        # Historical models skip User.save(); the runner assigns slugs itself.
        self.assertTrue(system.slug)

    def test_configured_superuser_is_created_once_with_its_seeds(self):
        """users.0003 creates the account unconditionally; a second run must
        not try again, and the seeds that need a superuser now have one."""
        credentials = {
            "DJANGO_SUPERUSER_USERNAME": "lite-seed-admin",
            "DJANGO_SUPERUSER_EMAIL": "lite-seed-admin@example.com",
            "DJANGO_SUPERUSER_PASSWORD": "lite-seed-pass",
        }
        with mock.patch.dict(os.environ, credentials):
            seeds.run_seeds()
            first = self._snapshot()
            seeds.run_seeds()
            self.assertEqual(self._snapshot(), first)

        admin = get_user_model().objects.get(username="lite-seed-admin")
        self.assertTrue(admin.is_superuser)
        self.assertTrue(admin.check_password("lite-seed-pass"))
        self.assertTrue(admin.slug)
        self.assertGreater(first["agents"], 0)
        self.assertGreater(first["action_templates"], 0)
        self.assertGreater(first["labelsets"], 0)

    def test_no_superuser_without_complete_credentials(self):
        with mock.patch.dict(os.environ, {"DJANGO_SUPERUSER_USERNAME": "half"}):
            os.environ.pop("DJANGO_SUPERUSER_PASSWORD", None)
            os.environ.pop("DJANGO_SUPERUSER_EMAIL", None)
            seeds.run_seeds()
        self.assertFalse(get_user_model().objects.filter(username="half").exists())

    def test_seeded_users_without_a_slug_get_one(self):
        seeds.run_seeds()
        users = get_user_model().objects
        users.filter(username="system").update(slug=None)
        seeds.run_seeds()
        self.assertTrue(users.get(username="system").slug)

    @staticmethod
    def _snapshot() -> dict:
        return {
            "badges": Badge.objects.count(),
            "categories": CorpusCategory.objects.count(),
            "installations": Installation.objects.count(),
            "users": get_user_model().objects.count(),
            "groups": Group.objects.count(),
            "agents": AgentConfiguration.objects.count(),
            "action_templates": CorpusActionTemplate.objects.count(),
            "labelsets": LabelSet.objects.count(),
        }

    def test_seed_migrations_run_in_dependency_order(self):
        loader = MigrationLoader(connection)
        ordered = [
            f"{m.app_label}.{m.name}"
            for m in seeds._seed_migrations_in_graph_order(loader)
        ]
        self.assertEqual(set(ordered), set(seeds.SEED_MIGRATIONS))
        self.assertEqual(len(ordered), len(set(ordered)))
        # The superuser exists before the seeds that only run for one.
        self.assertLess(
            ordered.index("users.0003_create_initial_superuser"),
            ordered.index("agents.0004_ensure_default_agents"),
        )
        self.assertLess(
            ordered.index("agents.0004_ensure_default_agents"),
            ordered.index("agents.0005_generate_missing_slugs"),
        )


class LiteCommandTests(SimpleTestCase):
    def test_lite_bootstrap_reports_what_it_did(self):
        for created, message in ((True, "created"), (False, "up to date")):
            out = io.StringIO()
            with mock.patch.object(
                lite_bootstrap, "bootstrap_database", return_value=created
            ):
                call_command(lite_bootstrap.Command(), stdout=out)
            self.assertIn(message, out.getvalue())

    def _run_lite(self, *args, frontend_dir):
        out = io.StringIO()
        with mock.patch.object(
            run_lite, "bootstrap_database"
        ) as bootstrap_db, mock.patch.object(
            run_lite, "start_embedded_worker"
        ) as start_worker, mock.patch.object(
            run_lite, "Server"
        ) as server, override_settings(
            LITE_FRONTEND_DIR=frontend_dir
        ):
            call_command(run_lite.Command(), *args, stdout=out)
        return SimpleNamespace(
            out=out.getvalue(),
            bootstrap=bootstrap_db,
            start_worker=start_worker,
            server=server,
        )

    def test_run_lite_bootstraps_starts_the_worker_and_serves(self):
        with tempfile.TemporaryDirectory() as build:
            (Path(build) / "index.html").write_text("<html></html>")
            run = self._run_lite("--port", "8123", frontend_dir=Path(build))
        run.bootstrap.assert_called_once_with()
        run.start_worker.assert_called_once_with()
        endpoints = run.server.call_args.kwargs["endpoints"]
        self.assertEqual(endpoints, ["tcp:port=8123:interface=127.0.0.1"])
        run.server.return_value.run.assert_called_once_with()
        self.assertIn("listening on http://127.0.0.1:8123", run.out)
        self.assertNotIn("No frontend build", run.out)

    def test_run_lite_without_a_frontend_build_or_worker(self):
        with tempfile.TemporaryDirectory() as empty:
            run = self._run_lite(
                "--no-worker", "--host", "0.0.0.0", frontend_dir=Path(empty)
            )
        run.start_worker.assert_not_called()
        self.assertIn("No frontend build", run.out)
        self.assertEqual(
            run.server.call_args.kwargs["endpoints"],
            ["tcp:port=8000:interface=0.0.0.0"],
        )

    def test_app_config(self):
        self.assertEqual(LiteConfig.name, "opencontractserver.lite")


class LiteSchemaEditorOperationTests(SimpleTestCase):
    """Schema operations a later migration can issue against a lite database."""

    databases = {"default"}

    def setUp(self):
        self.sqlite = ConnectionHandler(
            {"default": {"ENGINE": "opencontractserver.lite.db", "NAME": ":memory:"}}
        )["default"]
        self.addCleanup(self.sqlite.close)

    def _collected(self, operate) -> str:
        editor = self.sqlite.schema_editor(collect_sql=True)
        self.assertIsInstance(editor, DatabaseSchemaEditor)
        with editor:
            operate(editor)
        return "\n".join(editor.collected_sql)

    def test_postgres_only_indexes_and_constraints_are_no_ops(self):
        from opencontractserver.annotations.models import Embedding
        from opencontractserver.documents.models import DocumentPath

        hnsw = next(i for i in Embedding._meta.indexes if _is_postgres_only(i))
        exclusion = next(
            c
            for c in DocumentPath._meta.constraints
            if c.name == "one_corpus_per_document"
        )

        def operate(editor):
            editor.add_index(Embedding, hnsw, concurrently=True)
            editor.remove_index(Embedding, hnsw, concurrently=True)
            editor.add_constraint(DocumentPath, exclusion)
            editor.remove_constraint(DocumentPath, exclusion)

        self.assertEqual(self._collected(operate), "")

    def test_ordinary_indexes_still_reach_sqlite(self):
        from django.db import models

        from opencontractserver.annotations.models import Embedding

        index = models.Index(fields=["embedder_path"], name="lite_test_embedder_idx")
        sql = self._collected(lambda editor: editor.add_index(Embedding, index))
        self.assertIn("CREATE INDEX", sql)
        self.assertIn("lite_test_embedder_idx", sql)
        dropped = self._collected(lambda editor: editor.remove_index(Embedding, index))
        self.assertIn("DROP INDEX", dropped)

    def test_ordinary_constraints_still_reach_sqlite(self):
        from django.db import models

        from opencontractserver.annotations.models import Embedding

        constraint = models.UniqueConstraint(
            fields=["embedder_path"],
            condition=models.Q(document__isnull=False),
            name="lite_test_partial_unique",
        )
        added = self._collected(
            lambda editor: editor.add_constraint(Embedding, constraint)
        )
        self.assertIn("CREATE UNIQUE INDEX", added)
        removed = self._collected(
            lambda editor: editor.remove_constraint(Embedding, constraint)
        )
        self.assertIn("lite_test_partial_unique", removed)

    def test_array_defaults_are_quoted_as_json_text(self):
        editor = self.sqlite.schema_editor(collect_sql=True)
        self.assertEqual(editor.quote_value(["TEXT", "IMAGE"]), '\'["TEXT","IMAGE"]\'')
        self.assertEqual(editor.quote_value([]), "'[]'")
        self.assertEqual(editor.quote_value("plain"), "'plain'")


class AdmissionLockTests(SimpleTestCase):
    def test_no_advisory_lock_outside_postgresql(self):
        fake_connection = mock.Mock(vendor="sqlite")
        with mock.patch.object(upload_recovery, "connection", fake_connection):
            upload_recovery._admission_lock(mock.Mock(), "key")
        fake_connection.cursor.assert_not_called()

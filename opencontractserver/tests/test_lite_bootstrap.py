"""The lite profile's bootstrap, seeds and commands, run in-process.

These run in the main suite: the schema bootstrap targets a scratch SQLite
database registered next to the suite's own, and the seed runner is exercised
against the suite's database (its steps are plain ORM calls).
``opencontractserver/tests/lite`` repeats the bootstrap as a real subprocess.
"""

from __future__ import annotations

import contextlib
import io
import mimetypes
import os
import socket
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pdf2image
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import CommandError, call_command
from django.db import connection, connections
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from django.db.transaction import TransactionManagementError
from django.db.utils import ConnectionHandler
from django.test import SimpleTestCase, TestCase, override_settings

from opencontractserver import lite
from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.annotations.models import LabelSet
from opencontractserver.badges.models import Badge
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusActionTemplate,
    CorpusCategory,
)
from opencontractserver.lite import bootstrap, pdf_rendering, seeds
from opencontractserver.lite.apps import LiteConfig
from opencontractserver.lite.db.schema import DatabaseSchemaEditor, _is_postgres_only
from opencontractserver.lite.instance import DataDirectoryInUse, lock_data_directory
from opencontractserver.lite.management.commands import lite_bootstrap, run_lite
from opencontractserver.shared import db_utils
from opencontractserver.shared.db_portability import PostgresRunSQL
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
        ) as migrate, mock.patch.object(
            bootstrap, "superuser_configured", return_value=False
        ):
            created = bootstrap.bootstrap_database(SCRATCH)
        self.assertFalse(created)
        run_seeds.assert_not_called()
        migrate.assert_called_once_with(
            "migrate", database=SCRATCH, interactive=False, verbosity=0
        )

    def test_administrator_is_added_to_a_database_that_has_none(self):
        """Started without credentials first, then restarted with them."""
        for configured, exists, seeded in (
            (True, False, True),
            (True, True, False),
            (False, False, False),
        ):
            with self.subTest(configured=configured, exists=exists), mock.patch.object(
                bootstrap, "superuser_configured", return_value=configured
            ), mock.patch.object(
                bootstrap, "superuser_exists", return_value=exists
            ), mock.patch.object(
                bootstrap, "call_command"
            ), mock.patch.object(
                bootstrap, "run_seeds"
            ) as run_seeds:
                self.assertFalse(bootstrap.bootstrap_database(SCRATCH))
                self.assertEqual(run_seeds.called, seeded)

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

    def test_empty_credentials_are_no_credentials(self):
        """What lite.yml passes when the variables are not set."""
        empty = {
            "DJANGO_SUPERUSER_USERNAME": "",
            "DJANGO_SUPERUSER_EMAIL": "",
            "DJANGO_SUPERUSER_PASSWORD": "",
        }
        with mock.patch.dict(os.environ, empty):
            self.assertFalse(seeds.superuser_configured())
            seeds.run_seeds()
        self.assertFalse(get_user_model().objects.filter(username="").exists())

    def test_the_email_address_is_optional(self):
        credentials = {
            "DJANGO_SUPERUSER_USERNAME": "no-email",
            "DJANGO_SUPERUSER_PASSWORD": "lite-seed-pass",
        }
        with mock.patch.dict(os.environ, credentials):
            os.environ.pop("DJANGO_SUPERUSER_EMAIL", None)
            seeds.run_seeds()
        admin = get_user_model().objects.get(username="no-email")
        self.assertTrue(admin.is_superuser)

    def test_seeded_users_without_a_slug_get_one(self):
        seeds.run_seeds()
        users = get_user_model().objects
        users.filter(username="system").update(slug=None)
        seeds.run_seeds()
        self.assertTrue(users.get(username="system").slug)

    def test_the_personal_corpus_of_a_seeded_account_can_be_opened(self):
        """Its page is found by slug, and corpuses.0038 creates it without one."""
        credentials = {
            "DJANGO_SUPERUSER_USERNAME": "lite-seed-admin",
            "DJANGO_SUPERUSER_PASSWORD": "lite-seed-pass",
        }
        with mock.patch.dict(os.environ, credentials):
            seeds.run_seeds()
        corpus = Corpus.objects.get(creator__username="lite-seed-admin")
        self.assertTrue(corpus.is_personal)
        self.assertEqual(corpus.slug, "My-Documents")

    def test_missing_slugs_are_unique_and_others_are_kept(self):
        owner = get_user_model().objects.create_user("slug-owner", password="x")
        personal = Corpus.objects.get(creator=owner, is_personal=True)
        leases = Corpus.objects.create(title="Leases", creator=owner)
        second = Corpus.objects.create(title="Second", creator=owner)
        Corpus.objects.filter(pk=second.pk).update(title="Leases", slug="")
        Corpus.objects.filter(pk=personal.pk).update(slug=None)

        seeds.assign_missing_slugs()

        slugs = dict(Corpus.objects.filter(creator=owner).values_list("pk", "slug"))
        self.assertEqual(
            slugs,
            {personal.pk: "My-Documents", leases.pk: "Leases", second.pk: "Leases-2"},
        )

    def test_a_corpus_that_cannot_be_saved_does_not_stop_the_start(self):
        owner = get_user_model().objects.create_user("slug-owner", password="x")
        personal = Corpus.objects.get(creator=owner, is_personal=True)
        broken = Corpus.objects.create(title="Broken", creator=owner)
        Corpus.objects.filter(pk=broken.pk).update(preferred_llm="gone:model")
        Corpus.objects.filter(creator=owner).update(slug=None)

        with self.assertLogs(seeds.logger, "ERROR") as logs:
            seeds.assign_missing_slugs()

        self.assertIn(f"corpuses.Corpus {broken.pk}", logs.output[0])
        slugs = dict(Corpus.objects.filter(creator=owner).values_list("pk", "slug"))
        self.assertEqual(slugs, {personal.pk: "My-Documents", broken.pk: None})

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


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class LiteCommandTests(SimpleTestCase):
    def test_lite_bootstrap_reports_what_it_did(self):
        for created, message in ((True, "created"), (False, "up to date")):
            out = io.StringIO()
            with mock.patch.object(
                lite_bootstrap, "bootstrap_database", return_value=created
            ):
                call_command(lite_bootstrap.Command(), stdout=out)
            self.assertIn(message, out.getvalue())

    def _run_lite(self, *args, frontend_dir=Path("/no-build"), listens=True, **patches):
        """Run the command with everything it starts replaced by a mock."""
        out = io.StringIO()
        mocks = {
            "bootstrap_database": mock.Mock(),
            "recover_interrupted_work": mock.Mock(),
            "start_embedded_worker": mock.Mock(),
            "stop_embedded_worker": mock.Mock(),
            "superuser_exists": mock.Mock(return_value=True),
            "Server": mock.Mock(),
            **patches,
        }
        server = mocks["Server"].return_value
        server.listening_addresses = [("127.0.0.1", 1)] if listens else []
        server.run.side_effect = lambda: mocks["Server"].call_args.kwargs[
            "ready_callable"
        ]()
        calls = mock.Mock()
        for name, replacement in mocks.items():
            calls.attach_mock(replacement, name)
        with tempfile.TemporaryDirectory() as data_dir, mock.patch.multiple(
            run_lite, **mocks
        ), override_settings(
            LITE_FRONTEND_DIR=frontend_dir, LITE_DATA_DIR=Path(data_dir)
        ):
            try:
                call_command(run_lite.Command(), *args, stdout=out)
            except CommandError as error:
                return SimpleNamespace(out=out.getvalue(), error=str(error), **mocks)
        order = [call[0] for call in calls.mock_calls if call[0] in mocks]
        return SimpleNamespace(out=out.getvalue(), error=None, order=order, **mocks)

    def test_run_lite_bootstraps_starts_the_worker_and_serves(self):
        port = _free_port()
        with tempfile.TemporaryDirectory() as build:
            (Path(build) / "index.html").write_text("<html></html>")
            run = self._run_lite("--port", str(port), frontend_dir=Path(build))
        self.assertIsNone(run.error)
        # Recovery relies on nothing else running yet.
        self.assertEqual(
            run.order,
            [
                "bootstrap_database",
                "superuser_exists",
                "recover_interrupted_work",
                "start_embedded_worker",
                "Server",
                "stop_embedded_worker",
            ],
        )
        endpoints = run.Server.call_args.kwargs["endpoints"]
        self.assertEqual(endpoints, [f"tcp:port={port}:interface=127.0.0.1"])
        self.assertIn(f"listening on http://127.0.0.1:{port}", run.out)
        self.assertNotIn("No frontend build", run.out)
        self.assertNotIn("no administrator", run.out)

    def test_run_lite_without_a_frontend_build_worker_or_administrator(self):
        port = _free_port()
        run = self._run_lite(
            "--no-worker",
            "--host",
            "0.0.0.0",
            "--port",
            str(port),
            superuser_exists=mock.Mock(return_value=False),
        )
        run.start_embedded_worker.assert_not_called()
        run.recover_interrupted_work.assert_not_called()
        self.assertIn("No frontend build", run.out)
        self.assertIn("no administrator account", run.out)
        self.assertEqual(
            run.Server.call_args.kwargs["endpoints"],
            [f"tcp:port={port}:interface=0.0.0.0"],
        )

    def test_run_lite_on_a_busy_port_fails_before_touching_the_database(self):
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            run = self._run_lite("--port", str(busy.getsockname()[1]))
        self.assertIn("Cannot listen on 127.0.0.1:", run.error)
        run.bootstrap_database.assert_not_called()

    def test_run_lite_reports_a_server_that_never_listened(self):
        """Daphne only logs that and returns, which would look like success."""
        run = self._run_lite("--port", str(_free_port()), listens=False)
        self.assertIn("Could not listen on", run.error)
        self.assertNotIn("listening on", run.out)
        run.stop_embedded_worker.assert_called_once_with()

    def test_run_lite_refuses_a_directory_another_server_uses(self):
        with tempfile.TemporaryDirectory() as data_dir:
            first = lock_data_directory(Path(data_dir))
            try:
                with self.assertRaisesMessage(DataDirectoryInUse, data_dir):
                    lock_data_directory(Path(data_dir))
            finally:
                first.release()
            lock_data_directory(Path(data_dir)).release()

        in_use = mock.Mock(side_effect=DataDirectoryInUse("already running"))
        run = self._run_lite("--port", str(_free_port()), lock_data_directory=in_use)
        self.assertEqual(run.error, "already running")
        run.bootstrap_database.assert_not_called()

    def test_run_lite_stops_when_standard_input_closes(self):
        stopped = threading.Event()

        def call_from_thread(stop):
            stop()
            stopped.set()

        read_end, write_end = os.pipe()
        with os.fdopen(read_end, "rb") as stdin, mock.patch.object(
            run_lite.sys, "stdin", SimpleNamespace(buffer=stdin)
        ), mock.patch.object(run_lite.reactor, "callFromThread", call_from_thread):
            run = self._run_lite("--port", str(_free_port()), "--stop-with-stdin")
            self.assertFalse(stopped.wait(0.2))
            os.close(write_end)
            self.assertTrue(stopped.wait(5))
        run.Server.return_value.stop.assert_called_once_with()

    def test_run_lite_works_in_the_data_directory(self):
        """Relative writes must not land in an installation that is read-only."""
        before = Path.cwd()
        seen: list[Path] = []

        def lock(data_dir):
            seen.append(data_dir.resolve())
            return contextlib.nullcontext()

        run = self._run_lite(
            "--port",
            str(_free_port()),
            start_embedded_worker=mock.Mock(
                side_effect=lambda: seen.append(Path.cwd())
            ),
            lock_data_directory=mock.Mock(side_effect=lock),
        )
        self.assertIsNone(run.error)
        data_dir, working_dir = seen
        self.assertEqual(working_dir, data_dir)
        self.assertEqual(Path.cwd(), before)

    def test_app_config(self):
        self.assertEqual(LiteConfig.name, "opencontractserver.lite")

    def test_starting_the_app_replaces_what_the_system_may_lack(self):
        with mock.patch.object(pdf2image, "convert_from_bytes"):
            mimetypes.add_type("text/plain", ".mjs")
            LiteConfig("opencontractserver.lite", lite).ready()
            self.assertIs(
                pdf2image.convert_from_bytes, pdf_rendering.convert_from_bytes
            )
        self.assertEqual(mimetypes.guess_type("a.mjs")[0], "text/javascript")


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

    def test_null_equal_unique_constraints_become_expression_indexes(self):
        """Django leaves ``nulls_distinct=False`` out on SQLite, silently."""
        from opencontractserver.annotations.models import Annotation

        constraint = next(
            c
            for c in Annotation._meta.constraints
            if c.name == "annotation_unique_token_label_evidence_key"
        )
        added = self._collected(
            lambda editor: editor.add_constraint(Annotation, constraint)
        )
        self.assertIn("CREATE UNIQUE INDEX", added)
        self.assertIn("IFNULL(\"created_by_extract_id\", x'00')", added)
        self.assertIn("WHERE", added)
        removed = self._collected(
            lambda editor: editor.remove_constraint(Annotation, constraint)
        )
        self.assertIn("DROP INDEX", removed)

    def test_raw_index_sql_of_a_migration_is_translated(self):
        def operate(editor):
            editor.execute("DROP INDEX CONCURRENTLY IF EXISTS some_idx")
            editor.execute("CREATE INDEX CONCURRENTLY a ON t (b)")
            editor.execute("CREATE INDEX CONCURRENTLY c ON t USING gin (d)")

        self.assertEqual(
            self._collected(operate),
            "DROP INDEX IF EXISTS some_idx;\nCREATE INDEX a ON t (b);",
        )

    def test_postgres_only_sql_runs_on_postgresql_only(self):
        operation = PostgresRunSQL("ALTER TABLE t FORWARDS", "ALTER TABLE t BACKWARDS")
        self.assertEqual(
            self._collected(
                lambda editor: (
                    operation.database_forwards("app", editor, None, None),
                    operation.database_backwards("app", editor, None, None),
                )
            ),
            "",
        )
        postgres = mock.Mock()
        postgres.connection.vendor = "postgresql"
        postgres.connection.alias = "default"
        postgres.connection.ops.prepare_sql_script = lambda sql: [sql]
        operation.database_forwards("app", postgres, None, None)
        operation.database_backwards("app", postgres, None, None)
        self.assertEqual(
            [call.args[0] for call in postgres.execute.call_args_list],
            ["ALTER TABLE t FORWARDS", "ALTER TABLE t BACKWARDS"],
        )

    def test_array_defaults_are_quoted_as_json_text(self):
        editor = self.sqlite.schema_editor(collect_sql=True)
        self.assertEqual(editor.quote_value(["TEXT", "IMAGE"]), '\'["TEXT","IMAGE"]\'')
        self.assertEqual(editor.quote_value([]), "'[]'")
        self.assertEqual(editor.quote_value("plain"), "'plain'")


class AdmissionLockTests(SimpleTestCase):
    def test_no_advisory_lock_outside_postgresql(self):
        fake_connection = mock.Mock(vendor="sqlite")
        with mock.patch.object(db_utils, "connection", fake_connection):
            upload_recovery._admission_lock(mock.Mock(), "key")
        fake_connection.cursor.assert_not_called()

    def test_a_name_is_held_in_a_transaction_only(self):
        for vendor in ("sqlite", "postgresql"):
            outside = mock.Mock(vendor=vendor, in_atomic_block=False)
            with mock.patch.object(db_utils, "connection", outside):
                with self.assertRaises(TransactionManagementError):
                    db_utils.hold("key")
            outside.cursor.assert_not_called()

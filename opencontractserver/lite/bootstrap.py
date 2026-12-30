"""Create or upgrade the lite profile's SQLite database.

A fresh database is built **from the current models**, not by replaying the
migration history: ~35 of the ~400 migrations run PostgreSQL-only SQL
(``CREATE INDEX CONCURRENTLY``, plpgsql triggers, ``to_tsvector`` backfills) or
query through PostgreSQL-only historical fields, and a full replay takes
minutes on SQLite, which rebuilds a table for most ``ALTER``s. Every migration
on disk is then recorded as applied and the seed data is written by
``seeds.run_seeds``.

An existing database is upgraded with a normal ``migrate``, which applies only
the migrations added since it was created. If it has no administrator yet and
``DJANGO_SUPERUSER_*`` are now set, the seeds run again: they create the account
and the rows that belong to it. Accounts and corpuses without a slug get one.
"""

from __future__ import annotations

import logging
from importlib import import_module

from django.apps import apps
from django.core.management import call_command
from django.core.management.sql import emit_post_migrate_signal
from django.db import DEFAULT_DB_ALIAS, connections, router, transaction
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from django.utils.module_loading import module_has_submodule

from opencontractserver.lite.seeds import (
    assign_missing_slugs,
    run_seeds,
    superuser_configured,
    superuser_exists,
)
from opencontractserver.shared.db_portability import SQLITE

logger = logging.getLogger(__name__)


def bootstrap_database(using: str = DEFAULT_DB_ALIAS) -> bool:
    """Bring the database to the current schema; True if it was just created."""
    connection = connections[using]
    if connection.vendor != SQLITE:
        raise RuntimeError(
            "The lite bootstrap targets SQLite; run 'migrate' on "
            f"{connection.vendor}."
        )

    recorder = MigrationRecorder(connection)
    created = not (recorder.has_table() and recorder.applied_migrations())
    if created:
        logger.info(
            "Creating a new lite database at %s", connection.settings_dict["NAME"]
        )
        _create_schema_from_models(connection)
        # SQLite's schema editor cannot run inside a transaction.
        recorder.ensure_schema()
        with transaction.atomic(using=using):
            _record_all_migrations(connection)
            # Same order as ``migrate``: data steps first, then post_migrate
            # (content types, permissions, Django Walls' anonymous user).
            run_seeds(using)
            _emit_post_migrate(using)
    else:
        call_command("migrate", database=using, interactive=False, verbosity=0)
        if superuser_configured() and not superuser_exists(using):
            with transaction.atomic(using=using):
                run_seeds(using)
        # Databases created up to v4.0.0 have a "My Documents" without a slug.
        assign_missing_slugs(using)
    _install_one_corpus_per_document_triggers(connection)
    return created


def _create_schema_from_models(connection) -> None:
    """Create a table for every migratable model that does not have one yet."""
    existing = set(connection.introspection.table_names())
    with connection.schema_editor() as editor:
        for app_config in apps.get_app_configs():
            for model in router.get_migratable_models(
                app_config, connection.alias, include_auto_created=False
            ):
                if (
                    model._meta.can_migrate(connection)
                    and model._meta.db_table not in existing
                ):
                    editor.create_model(model)


def _record_all_migrations(connection) -> None:
    """Mark the on-disk migrations applied: the schema already matches them."""
    recorder = MigrationRecorder(connection)
    for app_label, name in sorted(MigrationLoader(connection).disk_migrations):
        recorder.record_applied(app_label, name)


def _emit_post_migrate(using: str) -> None:
    """Create content types, permissions and Django Walls' anonymous user.

    ``migrate`` imports each app's ``management`` module first: that import is
    what connects handlers such as Django Walls' to ``post_migrate``.
    """
    for app_config in apps.get_app_configs():
        if module_has_submodule(app_config.module, "management"):
            import_module(".management", app_config.name)
    emit_post_migrate_signal(verbosity=0, interactive=False, db=using)


def _install_one_corpus_per_document_triggers(connection) -> None:
    """Enforce ``DocumentPath``'s ``one_corpus_per_document`` rule on SQLite.

    PostgreSQL enforces it with an exclusion constraint, which SQLite does not
    have. The triggers are (re)created on every bootstrap because SQLite drops
    a table's triggers whenever a migration rebuilds the table.
    """
    from opencontractserver.documents.models import DocumentPath

    options = DocumentPath._meta
    quote = connection.ops.quote_name
    table = quote(options.db_table)
    document = quote(options.get_field("document").column)
    corpus = quote(options.get_field("corpus").column)
    pk = quote(options.pk.column)
    conflict = (
        f"SELECT RAISE(ABORT, 'one_corpus_per_document') WHERE EXISTS ("
        f"SELECT 1 FROM {table} WHERE {document} = NEW.{document} "
        f"AND {corpus} <> NEW.{corpus} AND {pk} IS NOT NEW.{pk})"
    )
    with connection.cursor() as cursor:
        for event in ("INSERT", f"UPDATE OF {document}, {corpus}"):
            name = quote(f"one_corpus_per_document_{event.split()[0].lower()}")
            cursor.execute(
                f"CREATE TRIGGER IF NOT EXISTS {name} BEFORE {event} ON {table} "
                f"BEGIN {conflict}; END"
            )

"""Seed data for a database built straight from the models.

The lite profile does not replay the migration history on a fresh SQLite
database (see ``bootstrap.py``), so the rows the *data* migrations create have
to be written some other way. Rather than copy them, this module re-runs the
``RunPython`` steps of the migrations named in ``SEED_MIGRATIONS``, in
migration-graph order, handing them what a migration gets: the historical
models of the final migration state (no custom managers or signal handlers).

``opencontractserver/tests/test_lite_components.py::LiteSeedRegistryTests``
requires every data migration to be classified, so a new seeding migration
cannot be forgotten here.
"""

from __future__ import annotations

import logging
import os
from types import SimpleNamespace
from typing import Any

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import DEFAULT_DB_ALIAS, connections
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.operations import RunPython
from django.db.models import Q

logger = logging.getLogger(__name__)

# Data migrations ("app_label.migration_name") that create rows on an empty
# database. Several only do so once a superuser exists, which is why
# ``users.0003_create_initial_superuser`` (driven by ``DJANGO_SUPERUSER_*``) is
# part of the list. Backfills that touch the seeded rows are included so the
# rows end up as they do after a full ``migrate``; ``assign_missing_slugs`` does
# what ``corpuses.0043_backfill_corpus_slugs`` would.
SEED_MIGRATIONS = frozenset(
    {
        "sites.0005_update_site_domain",
        "users.0003_create_initial_superuser",
        "users.0022_create_installation_record",
        "users.0024_setup_telemetry_periodic_task",
        "badges.0005_install_default_badges",
        "corpuses.0035_seed_default_categories",
        "corpuses.0038_create_personal_corpuses",
        "annotations.0070_seed_default_labelset",
        "annotations.0087_seed_authority_key_equivalence",
        "annotations.0092_load_authority_mappings_baseline",
        "agents.0004_ensure_default_agents",
        "agents.0005_generate_missing_slugs",
        "agents.0010_create_default_action_templates",
        "agents.0011_create_caml_article_writer_template",
        "agents.0012_update_corpus_agent_prompt",
        "agents.0013_backfill_and_tighten_agent_slug",
        "agents.0015_create_location_tagger_agent",
        "agents.0016_update_caml_article_writer_prompt",
        "agents.0017_update_document_description_prompt",
        "analyzer.0009_auto_load_doc_analyzers",
        "analyzer.0012_auto_sync_doc_analyzers",
        "analyzer.0013_sync_analyzer_input_schemas",
    }
)


# Creates the DJANGO_SUPERUSER_* account with a bare ``create_superuser``.
_SUPERUSER_MIGRATION = "users.0003_create_initial_superuser"


def _seed_migrations_in_graph_order(loader: MigrationLoader) -> list:
    ordered: dict = {}
    for leaf in loader.graph.leaf_nodes():
        for key in loader.graph.forwards_plan(leaf):
            if "{}.{}".format(*key) in SEED_MIGRATIONS:
                ordered.setdefault(key, loader.graph.nodes[key])
    return list(ordered.values())


def superuser_configured() -> bool:
    """Whether ``DJANGO_SUPERUSER_*`` name an account that can sign in.

    ``lite.yml`` passes the variables through even when they are unset, so an
    empty value means the same as a missing one.
    """
    return bool(
        os.environ.get("DJANGO_SUPERUSER_USERNAME")
        and os.environ.get("DJANGO_SUPERUSER_PASSWORD")
    )


def superuser_exists(using: str = DEFAULT_DB_ALIAS) -> bool:
    return get_user_model().objects.using(using).filter(is_superuser=True).exists()


def run_seeds(using: str = DEFAULT_DB_ALIAS) -> None:
    """Write the seed rows; running it again changes nothing.

    The data steps are get-or-create, except the superuser migration, which
    creates its account unconditionally. It is skipped once that account exists,
    and when there are no credentials to create one with.
    """
    connection = connections[using]
    loader = MigrationLoader(connection)
    historical_apps = loader.project_state().apps
    # Data migrations only read ``schema_editor.connection``; a real SQLite
    # schema editor cannot be opened inside the bootstrap's transaction.
    schema_editor: Any = SimpleNamespace(connection=connection)

    # users.0002 and its successors create this group and try to grant it
    # model permissions, but run before those permissions exist, so a freshly
    # migrated PostgreSQL database ends up with the bare group. Match that.
    historical_apps.get_model("auth", "Group").objects.using(using).get_or_create(
        name=settings.DEFAULT_PERMISSIONS_GROUP
    )

    create_superuser = superuser_configured() and not (
        get_user_model()
        .objects.using(using)
        .filter(username=os.environ["DJANGO_SUPERUSER_USERNAME"])
        .exists()
    )
    if create_superuser:
        # The migration does nothing unless this is set too; here it is optional.
        os.environ.setdefault("DJANGO_SUPERUSER_EMAIL", "")

    for migration in _seed_migrations_in_graph_order(loader):
        if (
            f"{migration.app_label}.{migration.name}" == _SUPERUSER_MIGRATION
            and not create_superuser
        ):
            continue
        for operation in migration.operations:
            if isinstance(operation, RunPython):
                logger.info("Seeding from %s.%s", migration.app_label, migration.name)
                operation.code(historical_apps, schema_editor)

    assign_missing_slugs(using)


def assign_missing_slugs(using: str = DEFAULT_DB_ALIAS) -> None:
    """Give every account and corpus without a slug one.

    A corpus's page is found by its creator's slug and its own, so without them
    it cannot be opened. ``save()`` assigns them (and an account's handle);
    rows made by a migration's historical models, such as the administrator and
    the "My Documents" corpus, never went through it.

    This runs on every start, so a row that ``save()`` refuses (its LLM provider
    may be gone, say) is left as it is rather than keep the server from starting.
    """
    from opencontractserver.corpuses.models import Corpus

    for model in (get_user_model(), Corpus):
        for row in model.objects.using(using).filter(Q(slug__isnull=True) | Q(slug="")):
            try:
                row.save()
            except ValidationError:
                logger.exception("No slug for %s %s", model._meta.label, row.pk)

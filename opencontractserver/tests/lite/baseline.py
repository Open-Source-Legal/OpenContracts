"""Create a lite database as an older release would have.

``python -m opencontractserver.tests.lite.baseline`` builds the schema from the
migration state below, the way ``lite/bootstrap.py`` builds it from the models,
adds the rows that later data migrations look for, and records those migrations
as applied. ``test_upgrade.py`` then upgrades it.
"""

from __future__ import annotations

import django

# Each app's last migration at the first release of the lite profile. Frozen: do
# not move it forward. Every later migration has to run on SQLite, because this
# is where existing lite databases started.
BASELINE = {
    "agents": "0018_agentconfiguration_system_instructions_mode",
    "analyzer": "0023_source_permission_hot_path_indexes",
    "annotations": "0106_annotation_version_decision",
    "badges": "0006_alter_badge_backend_lock",
    "conversations": "0018_conversation_memory_curated",
    "corpuses": "0060_corpus_default_agent",
    "document_imports": "0002_chunkeduploadsession_automation_credential",
    "documents": "0047_one_corpus_per_document",
    "extracts": "0030_source_permission_hot_path_indexes",
    "feedback": "0006_alter_userfeedback_backend_lock",
    "notifications": "0007_notification_analysis_idempotency_constraint",
    "research": "0005_researchreport_corpus_group",
    "sites": "0005_update_site_domain",
    "users": "0032_automationcredential",
    "worker_uploads": "0008_ingestion_run_policy",
}


def _create_rows(apps) -> None:
    """What that release left: a research report, the chat its run saved, and a thread
    with a vote that nothing has counted.
    """
    creator = apps.get_model("users", "User").objects.create(username="researcher")
    corpus = apps.get_model("corpuses", "Corpus").objects.create(
        title="Leases", creator=creator
    )
    apps.get_model("research", "ResearchReport").objects.create(
        corpus=corpus,
        creator=creator,
        prompt="When is rent due?",
        tool_call_log=[{"tool": "search_across_group", "args": {"query": "rent"}}],
    )
    chat = apps.get_model("conversations", "Conversation").objects.create(
        title="Chat about Leases", creator=creator
    )
    apps.get_model("conversations", "ChatMessage").objects.create(
        conversation=chat,
        creator=creator,
        msg_type="HUMAN",
        content="Execute the research task described in your instructions.",
    )
    thread = apps.get_model("conversations", "Conversation").objects.create(
        title="Rent", creator=creator, conversation_type="thread"
    )
    apps.get_model("conversations", "ConversationVote").objects.create(
        conversation=thread, creator=creator, vote_type="downvote"
    )


def create_baseline_database() -> None:
    from django.db import connection
    from django.db.migrations.loader import MigrationLoader
    from django.db.migrations.recorder import MigrationRecorder

    loader = MigrationLoader(None)
    newer = {
        descendant
        for app_label, name in BASELINE.items()
        for child in loader.graph.node_map[(app_label, name)].children
        if child.key[0] == app_label
        for descendant in loader.graph.backwards_plan(child.key)
    }
    # Third-party apps are taken as they are, and so are our apps without an
    # entry above unless they came later.
    newer |= {
        key
        for key, migration in loader.disk_migrations.items()
        if migration.__module__.startswith("opencontractserver.")
        and key[0] not in BASELINE
    }
    applied = set(loader.disk_migrations) - newer
    state = loader.project_state(sorted(applied))
    with connection.schema_editor() as editor:
        for model in state.apps.get_models():
            if model._meta.can_migrate(connection):
                editor.create_model(model)
    _create_rows(state.apps)
    recorder = MigrationRecorder(connection)
    recorder.ensure_schema()
    for app_label, name in sorted(applied):
        recorder.record_applied(app_label, name)


if __name__ == "__main__":
    django.setup()
    create_baseline_database()

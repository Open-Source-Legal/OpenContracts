"""Prevent user-facing code from growing new access policies."""

from functools import partial

import pytest

from opencontractserver.shared.architecture_audit import (
    inline_authorization,
    iter_authorization_consumers,
    iter_jobs_and_tools,
    iter_production_modules,
    iter_request_modules,
    iter_services,
    lookups_without_policy,
    superuser_checks,
)
from opencontractserver.tests.architecture.listed import ROOT, assert_only

BY_CREATOR = "Corpus by creator"

# Fetched by id and checked in the lines that follow, by a rule that needs the
# row. Take an entry out when the lookup goes. Do not add one: use
# ``BaseService.get_or_none``, ``owned_rows`` or a named policy.
_GRAPHQL = "config/graphql"
_AGENT_SOCKET = "config/websocket/consumers/unified_agent_conversation.py"
CHECKED_AFTER_LOOKUP = {
    f"{_GRAPHQL}/conversation_queries.py::_resolve_Query_moderation_metrics": [
        "Corpus by id"
    ],
    f"{_GRAPHQL}/corpus_mutations.py::_mutate_CreateCorpusMutation": ["Corpus by id"],
    f"{_GRAPHQL}/serializers.py::create": ["Annotation by id"],
    f"{_AGENT_SOCKET}::_corpus_default_agent": ["Corpus by id"],
    f"{_AGENT_SOCKET}::_async_set_conversation_title": ["Conversation by id"],
    "opencontractserver/analyzer/views.py::post": ["Analysis by id"],
    "opencontractserver/documents/readiness_views.py::_context": ["Document by id"],
    "opencontractserver/mcp/formatters.py::format_search_block": ["Document by id"],
    # The ids were checked just before: the results of a search.
    f"{_GRAPHQL}/search_queries.py::_resolve_Query_semantic_search": [
        "Annotation by id"
    ],
    "opencontractserver/mcp/tools.py::search_corpus": ["Document by id"],
    # The ids come from a count of the awards this person can see.
    f"{_GRAPHQL}/social_queries.py::_resolve_Query_community_stats": ["Badge by id"],
    # Whether a task of this installation is registered, for its administrators.
    "opencontractserver/analyzer/admin_views.py::get_available_analyzers": [
        "Analyzer by id"
    ],
}

# The same for tasks and agent tools that are told whom they act for.
_TOOLS = "opencontractserver/llms/tools"
_TASKS = "opencontractserver/tasks"
_UTILS = "opencontractserver/utils"
CHECKED_FOR_THE_USER = {
    # Whoever starts an agent checks what it is about. After that
    # ``pydantic_ai_tools.py::_check_target_permissions`` checks the ids of each call
    # (``test_tool_target_ids.py``).
    "opencontractserver/llms/agents/agent_factory.py::create_document_agent": [
        "Corpus by id",
        "Document by id",
    ],
    "opencontractserver/llms/agents/agent_factory.py::create_corpus_agent": [
        "Corpus by id"
    ],
    # Whom an agent asked in its own chat. Whether they may do it, the tool checks.
    "opencontractserver/llms/agents/core_agents.py::find_request": [
        "ChatMessage by creator"
    ],
    f"{_TOOLS}/core_tools/annotations.py::duplicate_annotations_with_label": [
        "Annotation by id"
    ],
    f"{_TOOLS}/core_tools/annotations.py::add_annotations_from_exact_strings": [
        "Corpus by id",
        "Document by id",
    ],
    f"{_TOOLS}/core_tools/document_indexing.py::create_document_index": [
        "Corpus by id",
        "Document by id",
    ],
    f"{_TOOLS}/core_tools/notes.py::get_notes_for_document_corpus": ["Document by id"],
    f"{_TOOLS}/core_tools/notes.py::update_document_note": ["Note by id"],
    f"{_TOOLS}/core_tools/notes.py::search_document_notes": ["Document by id"],
    f"{_TOOLS}/moderation_tools.py::add_thread_message": ["AgentConfiguration by id"],
    # Checked by the lines that follow, or locked after the check.
    f"{_TOOLS}/core_tools/caml_article.py::_apply_caml_article_edit": ["Corpus by id"],
    f"{_TOOLS}/pydantic_ai_tools.py::_check_target_permissions": ["model by id"],
    f"{_TASKS}/agent_tasks.py::generate_agent_response": ["ChatMessage by id"],
    f"{_TASKS}/agent_tasks.py::trigger_agent_responses_for_message": [
        "ChatMessage by id"
    ],
    f"{_TASKS}/agent_tasks.py::_run_agent_corpus_action_async": [
        "Corpus by id",
        "CorpusAction by id",
        "Document by id",
    ],
    f"{_TASKS}/agent_tasks.py::_run_agent_thread_action_async": [
        "Conversation by id",
        "CorpusAction by id",
    ],
    f"{_TASKS}/corpus_tasks.py::reembed_corpus": ["Corpus by id"],
    f"{_TASKS}/doc_tasks.py::convert_document_to_pdf": ["Document by id"],
    f"{_TASKS}/doc_tasks.py::ingest_doc": ["Document by id"],
    f"{_TASKS}/doc_tasks.py::retry_document_processing": ["Document by id"] * 2,
    f"{_TASKS}/extract_orchestrator_tasks.py::run_extract": ["Extract by id"],
    f"{_TASKS}/fork_tasks.py::fork_corpus": ["Corpus by id"] * 2,
    # Of the same import. ``finalize_corpus_import_relationships`` asks again whether the
    # importer may still add to the corpus (``import_destinations.py::may_still_annotate``).
    f"{_TASKS}/import_tasks_v2.py::_import_v2_relationships": ["Annotation by id"],
    # Counts what someone wrote, for a badge.
    f"{_TASKS}/badge_tasks.py::check_auto_badges": ["Corpus by id"],
    f"{_TASKS}/badge_tasks.py::_check_badge_criteria": [
        "Annotation by creator",
        *["ChatMessage by creator"] * 6,
    ],
    # Rows that the same job has just made or read, or made for this person before.
    f"{_TASKS}/corpus_tasks.py::process_corpus_action": ["CorpusActionExecution by id"],
    f"{_TASKS}/import_tasks_v2.py::_import_ingestion_sources": [
        "IngestionSource by creator"
    ],
    f"{_UTILS}/analyzer.py::import_annotations_from_analysis": ["Analysis by id"],
    f"{_UTILS}/etl.py::build_label_lookups": ["AnnotationLabel by id"],
    f"{_UTILS}/import_v2.py::import_md_description_revisions": ["Document by id"],
    f"{_UTILS}/import_v2.py::import_structural_annotation_set": [
        "Annotation by id",
        "StructuralAnnotationSet by creator",
    ],
    f"{_UTILS}/importing.py::import_annotations": ["Annotation by id"] * 2,
    f"{_UTILS}/importing.py::import_relationships": ["Annotation by id"] * 2,
    # Only tests call it, and ``fork_corpus`` checks again.
    f"{_UTILS}/corpus_forking.py::build_fork_corpus_task": ["Corpus by id"],
}

# The same for services. Each entry was read, and belongs under one of the headings.
_ANNOTATIONS = "opencontractserver/annotations/services"
_CONVERSATIONS = "opencontractserver/conversations"
_CORPUSES = "opencontractserver/corpuses/services"
_DOCUMENTS = "opencontractserver/documents"
_ENRICHMENT = "opencontractserver/enrichment/services"
_WORKERS = "opencontractserver/worker_uploads/services"
_PIPELINE = "opencontractserver/pipeline"
_COMMANDS = "opencontractserver/corpuses/management/commands"
_POLICIES = "opencontractserver/shared/services/authorization"
CHECKED_BY_THE_SERVICE = {
    # Checked by the lines before it, or after it.
    f"{_CORPUSES}/lifecycle.py::restore_document": ["Document by id"],
    "opencontractserver/badges/services/badge_service.py::revoke": ["UserBadge by id"],
    f"{_CORPUSES}/corpus_category_service.py::_category_to_change": [
        "CorpusCategory by id"
    ],
    f"{_DOCUMENTS}/services/summaries.py::revise": ["Corpus by id", "Document by id"],
    f"{_ENRICHMENT}/authority_frontier_service.py::delete_rows": [
        "AuthorityFrontier by id"
    ],
    f"{_ENRICHMENT}/authority_mapping_service.py::delete": [
        "AuthorityKeyEquivalence by id"
    ],
    f"{_ENRICHMENT}/authority_mapping_service.py::update": [
        "AuthorityKeyEquivalence by id"
    ],
    f"{_ENRICHMENT}/authority_namespace_service.py::delete": [
        "AuthorityNamespace by id"
    ],
    f"{_ENRICHMENT}/authority_namespace_service.py::update": [
        "AuthorityNamespace by id"
    ],
    "opencontractserver/extracts/services/metadata.py::set_document_value": [
        "Document by id"
    ],
    "opencontractserver/extracts/services/metadata.py::get_document_metadata": [
        "Corpus by id"
    ],
    "opencontractserver/extracts/services/metadata.py::get_metadata_completion_status": [
        "Corpus by id"
    ],
    f"{_WORKERS}/worker_account_service.py::set_active": ["WorkerAccount by id"],
    # Narrowed by ``filter_documents_in_scope``.
    "opencontractserver/extracts/services/extract_service.py::add_documents": [
        "Document by id"
    ],
    # Checked by the lines after it, by a rule that needs the row.
    "opencontractserver/analyzer/services/analysis_lifecycle_service.py"
    "::start_document_analysis": ["Analyzer by id"],
    f"{_CONVERSATIONS}/services/conversation_service.py::can_post": [
        "Conversation by id"
    ],
    f"{_CONVERSATIONS}/services/conversation_service.py::get_message_for_edit": [
        "ChatMessage by id"
    ],
    f"{_CONVERSATIONS}/services/conversation_service.py::roll_back": [
        "ModerationAction by id"
    ],
    f"{_CORPUSES}/corpus_actions.py::batch_run_on_corpus": ["CorpusAction by id"],
    f"{_CORPUSES}/corpus_actions.py::with_readable_setup": ["CorpusAction by id"],
    f"{_CORPUSES}/folders.py::get_folder_by_id": ["CorpusFolder by id"],
    "opencontractserver/users/services/automation_credentials.py::mint": [
        "Corpus by id"
    ],
    # Only its ID, for the audit trail, after the person was refused.
    f"{_CORPUSES}/artifact_service.py::_editable": ["Artifact by slug"],
    # Rows that the same method has just chosen, checked or made.
    f"{_ANNOTATIONS}/annotation_service.py::get_label_distribution_for_corpus": [
        "Document by id"
    ],
    f"{_CORPUSES}/folder_documents.py::move_documents_to_folder": [
        "DocumentPath by id"
    ],
    f"{_CORPUSES}/folders.py::_relocate_folder_documents_to_root": [
        "DocumentPath by id"
    ],
    f"{_CORPUSES}/paths.py::reconcile_paths_after_folder_change": [
        "DocumentPath by id"
    ],
    f"{_DOCUMENTS}/document_service.py::delete_documents": ["Document by id"],
    f"{_DOCUMENTS}/services/relationships.py::delete_all": [
        "DocumentRelationship by id"
    ],
    f"{_DOCUMENTS}/versioning.py::permanently_delete_document": ["DocumentPath by id"],
    f"{_ENRICHMENT}/authority_namespace_service.py::detail": ["CorpusReference by id"],
    f"{_ENRICHMENT}/crawl_authorities_service.py::crawl": ["Analysis by id"],
    f"{_ENRICHMENT}/crawl_authorities_service.py::_estimate_tokens": ["Corpus by id"],
    # A job. Whoever queues it is checked: ``enrichment_runs.py`` asks for an authority
    # administrator, and branding belongs to the owner of the corpus.
    f"{_ENRICHMENT}/crawl_authorities_service.py::discover_selected": [
        "AuthorityFrontier by id"
    ],
    f"{_CORPUSES}/branding.py::_ensure_readme_intelligence_block": ["Corpus by id"],
    f"{_CORPUSES}/branding.py::aregenerate_corpus_logo": ["Corpus by id"],
    f"{_CORPUSES}/branding.py::run_corpus_branding_async": ["Corpus by id"],
    # An operator's command, that installs corpuses for one account.
    f"{_ENRICHMENT}/authority_pack_service.py::_apply_metadata_schema": [
        "Corpus by id"
    ],
    f"{_ENRICHMENT}/authority_pack_service.py::_corpus_plans": [
        "Corpus by creator",
        "Corpus by id",
    ],
    f"{_ENRICHMENT}/authority_pack_service.py::_preflight_corpus_identities": [
        "Corpus by creator"
    ]
    * 2,
    # The rule is who made it, and it says so where it stands.
    f"{_ANNOTATIONS}/label_service.py::delete_labels": ["AnnotationLabel by creator"],
    "opencontractserver/document_imports/services.py::_get_owned_session": [
        "ChunkedUploadSession by creator"
    ],
    "opencontractserver/document_imports/services.py::complete_chunked_upload": [
        "ChunkedUploadSession by creator"
    ],
    f"{_ENRICHMENT}/enrichment_service.py::link_external_references": [
        "Corpus by creator"
    ],
    "opencontractserver/feedback/services/user_feedback_service.py::_set_feedback": [
        "UserFeedback by creator"
    ],
    # The ingestion pipeline and the benchmarks. A task or a command names the row, and
    # the user only owns what is made of it.
    "opencontractserver/benchmarks/runner.py::_evaluate": ["Datacell by id"],
    "opencontractserver/benchmarks/traversal_benchmark.py::run_one": ["Corpus by id"],
    f"{_PIPELINE}/base/chunked_parser.py::reassemble_and_finalize": ["Document by id"],
    f"{_PIPELINE}/base/file_converter.py::convert_document": ["Document by id"],
    f"{_PIPELINE}/base/parser.py::save_parsed_data": ["Corpus by id", "Document by id"],
    f"{_PIPELINE}/base/parser.py::_run_enrichment_stage": ["Document by id"],
    f"{_PIPELINE}/enrichers/pdf_outline_enricher.py::_enrich_document_impl": [
        "Document by id"
    ],
    **{
        f"{_PIPELINE}/parsers/{parser}_parser.py::_parse_document_impl": [
            "Document by id"
        ]
        for parser in ("docxodus", "liteparse", "llamaparse", "oc_markdown", "oc_text")
    },
    # An operator's command names the corpus.
    f"{_COMMANDS}/install_domain_pack.py::_wire_consumer_agent": ["Corpus by id"],
    # To give a row an address that its creator has not used yet.
    "opencontractserver/corpuses/models.py::save": ["Corpus by creator"],
    "opencontractserver/corpuses/models.py::get_or_create_personal_corpus": [
        "cls by creator"
    ],
    f"{_DOCUMENTS}/models.py::save": ["Document by creator"],
    f"{_DOCUMENTS}/document_service.py::change_creator": ["Document by creator"],
    # These answer for the rows, or for what hangs on one that the caller has checked.
    f"{_ANNOTATIONS}/annotation_service.py::count_attached": ["Corpus by id"],
    f"{_ANNOTATIONS}/annotation_service.py::creation_parents": ["Document by id"],
    f"{_CORPUSES}/action_rules.py::claim_agent_job": [
        "CorpusActionExecution by creator"
    ],
    f"{_DOCUMENTS}/services/document_records.py::change_error": ["Corpus by id"],
    f"{_CONVERSATIONS}/services/moderation_rules.py::reached": ["Conversation by id"],
    f"{_POLICIES}/discussions.py::lost_threads": ["Conversation by creator"],
    # Counts what someone made: votes, uploads, running reports.
    f"{_CONVERSATIONS}/signals.py::update_user_reputation": ["ChatMessage by creator"],
    f"{_DOCUMENTS}/document_service.py::uploaded_by": ["Document by creator"],
    "opencontractserver/research/services/research_reports.py::start": [
        "ResearchReport by creator"
    ],
}


def test_authorization_stays_in_services():
    paths = list(iter_authorization_consumers())
    assert {
        "agent_factory.py",
        "document_queries.py",
        "doc_tasks.py",
        "export_v2.py",
        "readiness_views.py",
        "unified_agent_conversation.py",
        "corpus_documents.py",
        "document_service.py",
    }.issubset({path.name for path in paths})
    hits = [
        f"{where}:{line} {name}"
        for path in paths
        for where in (path.relative_to(ROOT),)
        for line, name in inline_authorization(path.read_text(encoding="utf-8"))
    ]
    assert not hits, f"Use BaseService or a named domain policy instead: {hits}"


# Modules that ``iter_authorization_consumers`` leaves out, and that name a permission
# primitive. Everything in ``shared/services/authorization`` may, and so may a
# ``models.py`` that declares its grant tables.
GRANT_TABLES = {"walls.models"}
HOLDS_PRIMITIVES = {
    # What the policies are built on, and what everybody else asks.
    "opencontractserver/shared/Managers.py",
    "opencontractserver/shared/services/base.py",
    "opencontractserver/utils/permissioning.py",
    # The audit trail, and who wrote it.
    "opencontractserver/shared/access_events.py",
    "opencontractserver/shared/audit_actor.py",
    "opencontractserver/shared/openings.py",
    "opencontractserver/shared/refusals.py",
    # The admin site shows grants, walls and the audit trail.
    "opencontractserver/shared/admin.py",
    "opencontractserver/users/admin.py",
    # Commands that maintain them.
    "opencontractserver/users/management/commands/prune_audit_trail.py",
    "opencontractserver/users/management/commands/remove_unread_grants.py",
    # Tells whoever uploaded a document that somebody else has published it.
    "opencontractserver/corpuses/models.py",
    # Works on the corpuses that the account it is given can read.
    f"{_COMMANDS}/reconcile_authority_effective_date_states.py",
}


def test_every_other_module_with_a_permission_primitive_is_known():
    asking = set(iter_authorization_consumers())
    found = {
        path.relative_to(ROOT).as_posix(): {name for _, name in hits}
        for path in iter_production_modules()
        if path not in asking
        and (hits := list(inline_authorization(path.read_text(encoding="utf-8"))))
    }
    holders = {
        where
        for where, names in found.items()
        if not where.startswith(f"{_POLICIES}/")
        and not (where.endswith("/models.py") and names <= GRANT_TABLES)
    }
    new = sorted(holders - HOLDS_PRIMITIVES)
    assert not new, f"Ask BaseService or a named domain policy instead: {new}"
    assert holders == HOLDS_PRIMITIVES, "Take these out of HOLDS_PRIMITIVES"


# These read the flag itself: they define the role, hand it out, or pick an account to
# own what an installation starts with. Nothing here decides who may do something.
READS_THE_FLAG = {
    "opencontractserver/shared/services/authorization/roles.py",
    # Django's own permissions depend on the flag.
    "opencontractserver/shared/grant_cache.py",
    "config/graphql_auth0_auth/utils.py",
    "opencontractserver/users/checks.py",
    # Compares two accounts.
    "opencontractserver/users/services/user_service.py",
    "opencontractserver/worker_uploads/models.py",
    "opencontractserver/analyzer/utils.py",
    "opencontractserver/annotations/label_set_seeds.py",
    "opencontractserver/corpuses/management/commands/ingest_corpus.py",
    "opencontractserver/corpuses/template_seeds.py",
    "opencontractserver/lite/seeds.py",
}


def test_one_module_says_who_administers_the_installation():
    lines = {
        f"{path.relative_to(ROOT).as_posix()}": superuser_checks(
            path.read_text(encoding="utf-8")
        )
        for path in iter_production_modules()
    }
    found = {where: list(hits) for where, hits in lines.items()}
    readers = {where for where, hits in found.items() if hits}
    new = [f"{where}:{found[where]}" for where in sorted(readers - READS_THE_FLAG)]
    assert not new, f"Ask roles.site_admin instead of reading is_superuser: {new}"
    assert readers == READS_THE_FLAG, "Take these out of READS_THE_FLAG"


@pytest.mark.parametrize(
    "source, expected",
    [
        ("if user.is_superuser: pass", [1]),
        ("getattr(user, 'is_superuser', False)", [1]),
        ("User.objects.filter(is_superuser=True)", [1]),
        ("Q(creator__is_superuser=True)", [1]),
        ("site_admin(user)", []),
        ("list_display = ['is_superuser']", []),
    ],
)
def test_guard_sees_who_reads_the_flag(source, expected):
    assert list(superuser_checks(source)) == expected


@pytest.mark.parametrize(
    "source",
    [
        "from guardian.shortcuts import get_objects_for_user as permitted",
        "import guardian.shortcuts as g",
        "from walls.shortcuts import get_objects_for_user as permitted",
        "import walls.barriers as b",
        "from app.models import CorpusUserObjectPermission as Table",
        "await sync_to_async(row.user_can)(user, action)",
        "Doc.objects.visible_to_user(user)",
        "if row.creator_id == info.context.user.pk: pass",
        "if message.author_id != user.id: pass",
        "if row.creator_id == user_id: pass",
        "if row.creator_id == self.user_id: pass",
        "if row.creator_id == self.scope['user'].id: pass",
        "if actor.id == row.creator.id: pass",
        "if row.creator == actor: pass",
    ],
)
def test_guard_catches_bypasses(source):
    assert list(inline_authorization(source))


@pytest.mark.parametrize(
    "source",
    [
        "if copy.creator_id == original.creator_id: pass",
        "if row.creator_id is None: pass",
    ],
)
def test_guard_leaves_comparisons_of_rows_alone(source):
    assert not list(inline_authorization(source))


BY_POLICY = (
    "Fetch the row with BaseService.get_or_none, or with owned_rows if it stays "
    "with its author"
)
for_a_user = partial(lookups_without_policy, for_a_user=True)


def test_requests_do_not_fetch_rows_by_creator_or_id_alone():
    assert_only(
        CHECKED_AFTER_LOOKUP, iter_request_modules(), lookups_without_policy, BY_POLICY
    )


def test_tasks_and_tools_do_not_fetch_rows_by_creator_or_id_alone():
    assert_only(CHECKED_FOR_THE_USER, iter_jobs_and_tools(), for_a_user, BY_POLICY)


def test_services_account_for_each_row_they_fetch_by_creator_or_id_alone():
    """Checking a row is their work, so a new entry is fine once somebody has read it."""
    assert_only(CHECKED_BY_THE_SERVICE, iter_services(), for_a_user, BY_POLICY)


@pytest.mark.parametrize(
    "source, expected",
    [
        ("Corpus.objects.get(pk=pk, creator=user)", "Corpus by creator"),
        ("Corpus.objects.filter(creator_id=user.pk).first()", "Corpus by creator"),
        ("await Document.objects.aget(id=pk)", "Document by id"),
        ("Note.objects.select_related('corpus').get(pk=pk)", "Note by id"),
        ("Note.all_objects.filter(pk=pk).first()", "Note by id"),
        ("Corpus.objects.filter(readable(Corpus, user)).get(pk=pk)", None),
        ("CorpusFolder.objects.get(pk=pk, corpus=corpus)", None),
        ("MessageVote.objects.filter(message=message, creator=user)", None),
        ("rows.filter(creator=user)", None),
        ("ChatMessage.objects.filter(author=user)", "ChatMessage by creator"),
        ("Document.objects.get(slug=slug)", "Document by slug"),
        ("Document.objects.get(slug=slug, creator__slug=owner)", "Document by slug"),
        ("list(Agent.objects.filter(slug__in=slugs)[:5])", "Agent by slug"),
        ("list(Document.objects.filter(pk__in=ids))", "Document by id"),
        ("Document.objects.filter(pk__in=ids).order_by('pk')", "Document by id"),
        ("Document.objects.filter(pk__in=rows.values('pk'))", None),
        ("Document.objects.filter(pk__in=ids).filter(readable(Document, user))", None),
        ("get_object_or_404(Document, pk=pk)", "Document by id"),
        ("await aget_object_or_404(Document.objects.all(), pk=pk)", "Document by id"),
        ("get_object_or_404(Document, pk=pk, creator=user)", "Document by creator"),
        ("get_object_or_404(receipts_for_token(token), pk=pk)", None),
        ("get_object_or_404(visible, pk=pk)", None),
        ("Corpus.objects.select_for_update().get(pk=corpus.pk)", None),
        # What follows the filter does not matter.
        ("Corpus.objects.filter(pk=pk).delete()", "Corpus by id"),
        ("Corpus.objects.filter(pk=pk).update(title=title)", "Corpus by id"),
        ("Corpus.objects.filter(id=pk).exists()", "Corpus by id"),
        ("Corpus.objects.filter(pk=pk).values_list('title')[0]", "Corpus by id"),
        ("Corpus.objects.filter(pk=pk).last()", "Corpus by id"),
        ("for row in Corpus.objects.filter(pk__in=ids): pass", "Corpus by id"),
        ("[row.title for row in Corpus.objects.filter(pk__in=ids)]", "Corpus by id"),
        # Nor how the ids were put together.
        ("Corpus.objects.filter(pk__in=list(ids))", "Corpus by id"),
        ("Corpus.objects.filter(pk__in=[decode(x)[1] for x in ids])", "Corpus by id"),
        ("Corpus.objects.in_bulk(ids)", "Corpus by id"),
        ("Corpus.objects.in_bulk([row.corpus_id for row in rows])", None),
        ("Corpus.objects.filter(pk__in={row.pk for row in rows})", None),
        ("Corpus.objects.get(id=corpus.pk)", None),
        # Other ways to say who made it, and which model it is.
        ("Corpus.objects.filter(Q(creator=user) | Q(is_public=True))", BY_CREATOR),
        ("Corpus.objects.filter(creator__id=user.pk)", BY_CREATOR),
        ("Corpus.objects.filter(parent__creator=user)", BY_CREATOR),
        ("Corpus.objects.filter(creator=None)", None),
        ("models.Corpus.objects.get(pk=pk)", "Corpus by id"),
        ("sync_to_async(Corpus.objects.get)(pk=pk)", "Corpus by id"),
        (
            "database_sync_to_async(Corpus.objects.filter(pk=pk).first)()",
            "Corpus by id",
        ),
        # A function that is handed the rows may check them.
        ("in_scope(user, Corpus.objects.filter(pk__in=ids)).count()", None),
    ],
)
def test_lookup_guard(source, expected):
    assert {what for *_, what in lookups_without_policy(source)} == (
        {expected} if expected else set()
    )


def test_lookups_count_only_where_a_user_is_named():
    lookup = "    return Corpus.objects.get(pk=pk)\n"
    for signature, expected in (
        ("def task(pk):\n", []),
        ("def task(pk, user_id):\n", ["Corpus by id"]),
        ("async def tool(pk, *, creator_id):\n", ["Corpus by id"]),
    ):
        hits = lookups_without_policy(signature + lookup, for_a_user=True)
        assert [what for *_, what in hits] == expected

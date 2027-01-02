"""``explain_access`` answers for every rule, wherever it is.

A rule that is not in the policy table is recognised by what such functions are called
(``can_…``, ``…able``, ``…_error``, ``…_beyond``) or, in a service, by asking who somebody is
(``owns``, ``administers`` …). It is in ``explain.py::OTHER_RULES``, or its service adds it
with ``also_decides``. A service that asks for a right and nothing more needs neither. One
that asks for more under another name is for review: nothing finds it here.
"""

import ast
import re
from collections.abc import Iterator

from django.apps import apps

from opencontractserver.shared.architecture_audit import GRAPHQL_DIR
from opencontractserver.shared.services.authorization.explain import (
    DELETED_ALONG,
    OTHER_RULES,
    load_service_rules,
)
from opencontractserver.shared.services.authorization.other_rules import SERVICE_RULES
from opencontractserver.shared.services.authorization.policies import policy_for

SERVER = GRAPHQL_DIR.parents[1] / "opencontractserver"
PACKAGE = SERVER / "shared/services/authorization"

_A_RULE = re.compile(r"^_?(can|may)(_|$)|(able|_error|_beyond)$")
_ASKS_WHO = {
    "administers",
    "administers_authorities",
    "is_authority_admin",
    "is_creator",
    "own_row",
    "owned_rows",
    "owns",
    "site_admin",
}

_ACTIONS = "corpuses/services/action_rules.py"
_ANALYSES = "analyzer/services/analysis_lifecycle_service.py"
_LABELS = "annotations/services/label_rules.py"
_MODERATION = "conversations/services/moderation_rules.py"
_THREADS = "conversations/services/conversation_service.py"

_ADMINISTRATORS = "For site administrators, whichever row it is."
_ASKS_THE_POLICY = "Asks the policy of the model, and nothing more."
_CONDITION = "A condition of a query, or the start of one."
_INPUT = "About what somebody sent, and not who they are."
_AUTHORITIES = "For authority administrators, as the policy of the registry says."
_OTHERS = "READ, and nobody votes on what is their own."
_OWN = "Lists what is one's own, or more for site administrators."
_TOKENS = "Whoever may issue upload tokens, as create_token says."

# Rules that say nothing about one row by themselves, or say what another one does. A name
# that ends in a slash stands for all in that folder.
PART_OF_ANOTHER = {
    "__init__.py::may": "The policy of the model.",
    "annotation_rights.py::can": "The policy of annotations and relationships.",
    "annotations.py::_readable": _CONDITION,
    "deletion.py::column_reaches_beyond": "A part of delete_column.",
    "labels.py::label_reaches_beyond": "A part of require_change.",
    "links.py::_missing_or_readable": _CONDITION,
    "links.py::_readable": _CONDITION,
    "links.py::_source_is_readable": _CONDITION,
    "lookups.py::is_readable": _ASKS_THE_POLICY,
    "notes.py::can_read_note": "READ in the policy of a note.",
    "policies.py::can": "The policy of the model.",
    "retrieval.py::retrievable": _CONDITION,
    "standard.py::shared_beyond": "Says who reads along, and not who may.",
    # In the services.
    f"{_LABELS}::can_ensure_label": "can_use_label for a label by its name.",
    f"{_LABELS}::can_show": "Takes a corpus and a label set.",
    f"{_LABELS}::can_use_label": "For whoever adds something to a corpus.",
    "conversations/services/mentions.py::_writable": _CONDITION,
    f"{_MODERATION}::_moderates_context": "A part of can_moderate.",
    f"{_MODERATION}::_started": "A part of can_moderate.",
    f"{_MODERATION}::can_undo": "Takes the conversation, and how to take it back.",
    f"{_MODERATION}::moderation_history": "Lists what one moderates, or all of it for "
    "site administrators.",
    f"{_ACTIONS}::_may_start": "A part of can_start.",
    f"{_ACTIONS}::can_use_resource": "What an action may use. Takes its corpus.",
    f"{_ACTIONS}::claim_agent_job": "can_start or configuration_allowed, for a job.",
    f"{_ACTIONS}::configuration_allowed": "A part of can_start, about the installer.",
    "corpuses/services/folder_rules.py::can_access_folder": "The policy of a folder.",
    "corpuses/services/import_destinations.py::may_still_annotate": "destinations, for a "
    "job.",
    "users/services/user_service.py::may_do_more": "Compares two accounts.",
    "agents/services/agent_configuration_service.py::create_agent": _ADMINISTRATORS,
    f"{_ANALYSES}::_may_change": "runnable_corpus, for a run that has begun.",
    f"{_ANALYSES}::_may_store_results": "The same for what the run has found.",
    f"{_ANALYSES}::_runs_as_admin": "A part of runnable_corpus.",
    f"{_ANALYSES}::may_publish": "A part of publishable.",
    "annotations/services/relationship_service.py::_editable": _ASKS_THE_POLICY,
    "badges/services/badge_service.py::_criteria_error": _INPUT,
    "badges/services/badge_service.py::_runs": "A part of award and revoke.",
    "badges/services/badge_service.py::create": _ADMINISTRATORS,
    f"{_THREADS}::can_post": "postable, for a conversation by its ID.",
    f"{_THREADS}::can_read": "The policy of a conversation.",
    f"{_THREADS}::content_error": _INPUT,
    f"{_THREADS}::delete": "can_remove.",
    f"{_THREADS}::find_request": "An agent asks the person it talks to.",
    f"{_THREADS}::is_private_chat_of": "Says who reads along, and not who may.",
    f"{_THREADS}::may_run": "can_moderate or can_remove, for an agent.",
    f"{_THREADS}::resumable": "postable, for a chat about the same matter.",
    "conversations/services/moderators.py::_permissions_error": _INPUT,
    "conversations/services/votes.py::vote_on_message": _OTHERS,
    "conversations/services/votes.py::vote_on_thread": _OTHERS,
    "corpuses/services/artifact_service.py::_corpus_readable": _ASKS_THE_POLICY,
    "corpuses/services/artifact_service.py::_editable": _ASKS_THE_POLICY,
    "corpuses/services/corpus_actions.py::_changes": "update_action, to explain it.",
    "corpuses/services/corpus_actions.py::_moderator_error": _INPUT,
    "corpuses/services/corpus_actions.py::_setup_error": _INPUT,
    "corpuses/services/corpus_actions.py::create_action": "CRUD in the policy of the "
    "corpus, and site administrators for an action of all corpuses.",
    "corpuses/services/corpus_actions.py::runs_by_hand": _ADMINISTRATORS,
    "corpuses/services/corpus_category_service.py::_category_to_change": _ADMINISTRATORS,
    "corpuses/services/corpus_category_service.py::create_category": _ADMINISTRATORS,
    "corpuses/services/corpus_category_service.py::update_category": _ADMINISTRATORS,
    "corpuses/services/corpus_documents.py::_may_file": "UPDATE in the policy of the "
    "corpus, for a document that it has.",
    "corpuses/services/corpus_documents.py::readable_article_versions": "READ in the "
    "policy of a document, and the creator of the corpus reads its article.",
    "corpuses/services/corpus_service.py::embedder_change_error": "UPDATE in the policy "
    "of the corpus. Then it is about the embedder.",
    "corpuses/services/corpus_service.py::embedder_error": _INPUT,
    "corpuses/services/corpus_service.py::get_by_slug": "Puts one's own corpus first.",
    "corpuses/services/labels.py::can_use": "can_use_label.",
    "corpuses/services/visibility.py::label_set_error": "can_show, for a public corpus.",
    "corpuses/services/votes.py::cast_vote": _OTHERS,
    "document_imports/services.py::_publication_error": "publish_error, for an import.",
    "document_imports/services.py::list_chunked_sessions_for_admin": _ADMINISTRATORS,
    "documents/services/ingestion_admin.py::list_corpus_imports": _ADMINISTRATORS,
    "documents/services/ingestion_admin.py::list_documents": _ADMINISTRATORS,
    "documents/services/pipeline_settings.py::for_change": _ADMINISTRATORS,
    "documents/services/relationships.py::_type_error": _INPUT,
    "enrichment/services/": _AUTHORITIES,
    "extracts/services/extract_service.py::_deletes_column": "delete_column, to explain it.",
    "extracts/services/extract_service.py::_editable": _CONDITION,
    "extracts/services/extract_service.py::lock_editable": _ASKS_THE_POLICY,
    "feedback/services/user_feedback_service.py::_set_feedback": "COMMENT in the policy "
    "of the annotation. Everybody has an entry of their own.",
    "research/services/research_reports.py::request_cancel": "cancel, for a loaded one.",
    "users/services/automation_credentials.py::_managed_credentials": _OWN,
    "users/services/automation_credentials.py::_management_corpuses": "A part of "
    "_check_issuance.",
    "users/services/automation_credentials.py::management_scopes": _ADMINISTRATORS,
    "users/services/automation_credentials.py::revoke": _OWN,
    "users/services/user_service.py::get_award_recipients": "The policy of a user.",
    "worker_uploads/services/corpus_access_token_service.py::list_for_corpus": _TOKENS,
    "worker_uploads/services/corpus_access_token_service.py::revoke_token": _TOKENS,
    "worker_uploads/services/worker_account_service.py::create_worker_account": _ADMINISTRATORS,
    "worker_uploads/services/worker_account_service.py::list_visible_accounts": _ADMINISTRATORS,
    "worker_uploads/services/worker_account_service.py::set_active": _ADMINISTRATORS,
    "worker_uploads/services/worker_document_upload_service.py::list_all_for_admin": _ADMINISTRATORS,
    "worker_uploads/services/worker_document_upload_service.py::list_for_corpus": _TOKENS,
}


def _names(path, asks_who: bool) -> Iterator[str]:
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        called = {
            getattr(call.func, "id", getattr(call.func, "attr", None))
            for call in ast.walk(node)
            if isinstance(call, ast.Call)
        }
        if _A_RULE.search(node.name) or (asks_who and called & _ASKS_WHO):
            yield node.name


def _found() -> set[str]:
    services = [*SERVER.glob("*/services/**/*.py"), *SERVER.glob("*/services.py")]
    services.append(SERVER / "documents/document_service.py")
    return {
        f"{path.name}::{name}"
        for path in PACKAGE.glob("*.py")
        for name in _names(path, asks_who=False)
    } | {
        f"{path.relative_to(SERVER).as_posix()}::{name}"
        for path in services
        # Those in ``shared`` are what all others inherit.
        if SERVER / "shared" not in path.parents
        for name in _names(path, asks_who=True)
    }


def _explained() -> set[str]:
    load_service_rules()
    services = (rules.values() for rules in SERVICE_RULES.values())
    return {
        rule.decided_by
        for rules in (*OTHER_RULES.values(), *services)
        for rule in rules
    }


def _stands_for(entry: str, where: str) -> bool:
    return where.startswith(entry) if entry.endswith("/") else where == entry


def test_every_rule_is_explained():
    found, explained = _found(), _explained()
    assert len(explained) > 20
    unknown = {
        where
        for where in found - explained
        if not any(_stands_for(entry, where) for entry in PART_OF_ANOTHER)
    }
    assert not unknown, (
        "Add these with also_decides, or say in PART_OF_ANOTHER which rule they belong "
        f"to: {sorted(unknown)}"
    )
    idle = {
        entry
        for entry in PART_OF_ANOTHER
        if not any(_stands_for(entry, where) for where in found - explained)
    }
    assert not idle, f"Take these out of PART_OF_ANOTHER: {sorted(idle)}"


def test_an_explanation_names_a_rule_that_is_there():
    for where in _explained() | {DELETED_ALONG.decided_by}:
        file, _, name = where.partition("::")
        path = (SERVER if "/" in file else PACKAGE) / file
        assert path.exists(), where
        names = {
            node.name
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        }
        assert name in names, where


def test_a_service_rule_is_about_a_model_that_has_a_policy():
    load_service_rules()
    for label in SERVICE_RULES:
        assert policy_for(apps.get_model(label)), label

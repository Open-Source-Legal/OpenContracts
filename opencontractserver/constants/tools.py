"""
Constants for agent tool configuration.

Defines the namespace prefix used by all agent tools in PipelineSettings.
Tool-specific constants should remain in their own constants modules
(e.g. ``constants/web_search.py``).
"""

from opencontractserver.types.enums import PermissionTypes

# ---------------------------------------------------------------------------
# PipelineSettings namespace prefix for agent tool secrets/settings
# ---------------------------------------------------------------------------
# Tool secrets are stored under a "tool:" namespace in PipelineSettings
# encrypted_secrets to distinguish them from pipeline component secrets.
TOOL_SETTINGS_PREFIX = "tool:"


# ---------------------------------------------------------------------------
# Actor-identity parameters bound from the agent factory
# ---------------------------------------------------------------------------
# ``build_inject_params_for_context`` (``llms/tools/tool_factory.py``) fills
# every tool parameter named here from the factory's ``user_id`` and hides it
# from the LLM. The convention is name-based: a tool declares who acts by
# naming its parameter from this set, and the caller can never substitute a
# different actor. A new identity parameter (``reviewer_id``, ``actor_id``,
# ...) MUST be added here — an unlisted name is exposed to the LLM as an
# ordinary argument and reopens the actor-substitution gap this set closes.
TOOL_ACTOR_IDENTITY_PARAMS = frozenset(
    {"author_id", "creator_id", "user_id", "moderator_id"}
)


# ---------------------------------------------------------------------------
# What ``ask_document`` says about the call of its sub-agent that needs approval
# ---------------------------------------------------------------------------
# It adds these to its own arguments: the call that waits and the title of the
# document, which the chat shows (``CorpusChat.tsx``), and the approved calls before
# it, with their results. An argument with a leading underscore never reaches a tool.
SUB_TOOL_NAME = "_sub_tool_name"
SUB_TOOL_ARGUMENTS = "_sub_tool_arguments"
SUB_TOOL_DOCUMENT = "_sub_tool_document"
SUB_TOOLS_CARRIED_OUT = "_sub_tools_carried_out"

# How what a tool says to the model begins when it did not work.
TOOL_ERROR_PREFIX = "[Tool error]"


# ---------------------------------------------------------------------------
# Tools that change a document's entry in a corpus, and not the document
# ---------------------------------------------------------------------------
# A document's path and its summary belong to the corpus, and so does what a run writes.
# Agents ask for this right on the corpus, the one the service behind the tool asks for,
# and only for READ on the document.
CORPUS_ENTRY_RIGHTS = {
    "move_document": PermissionTypes.UPDATE,
    "rename_document": PermissionTypes.UPDATE,
    "delete_document": PermissionTypes.DELETE,
    "update_document_summary": PermissionTypes.UPDATE,
    "start_extract": PermissionTypes.UPDATE,
    "start_analysis": PermissionTypes.UPDATE,
}
# For superusers these take READ there, and the service decides about the rest
# (``AnalysisLifecycleService.runnable_corpus``).
ADMINISTRATORS_NEED_READ = frozenset({"start_analysis"})


# ---------------------------------------------------------------------------
# Tools whose answer follows the acting user rather than the agent's corpus
# ---------------------------------------------------------------------------
# These list or read whatever the actor can see, in any corpus, or the actor's
# own fieldsets, extracts and analyses. In a chat the actor is also the reader,
# so that is what they asked for. An unattended corpus action answers everyone
# who can read the corpus, so ``RunScope`` leaves these out unless the person
# who triggered the run is the person who installed the action.
ACTOR_SCOPED_TOOLS = frozenset(
    {
        "search_across_corpora",
        "get_document_references",
        "read_reference_target",
        "find_documents_citing",
        "get_reference_neighborhood",
        "list_fieldsets",
        "list_analyzers",
        "list_recent_extracts",
        "list_recent_analyses",
        "start_deep_research",
        "check_deep_research_status",
    }
)

# These create corpuses, or write to one they find by its title, so the corpus
# of the agent says nothing about where they act. ``RunScope`` leaves them out
# of every unattended run.
CORPUS_CREATING_TOOLS = frozenset({"bootstrap_authority_corpus", "crawl_authorities"})


# ---------------------------------------------------------------------------
# Pagination limits for extract/analyzer discovery tools
# ---------------------------------------------------------------------------
# Hard cap that callers cannot exceed regardless of requested ``limit``.
EXTRACT_ANALYZER_TOOL_MAX_LIST_LIMIT = 100
# Default when the LLM omits ``limit`` on discovery tools (``list_fieldsets``
# / ``list_analyzers``).
EXTRACT_ANALYZER_TOOL_DEFAULT_LIST_LIMIT = 20
# Default for the "recent runs" tools (``list_recent_extracts`` /
# ``list_recent_analyses``) — kept smaller than the discovery default
# because the LLM typically only wants a handful of recent runs.
EXTRACT_ANALYZER_TOOL_DEFAULT_RECENT_LIMIT = 10


# ---------------------------------------------------------------------------
# Pagination limits for the corpus file-management search tool
# ---------------------------------------------------------------------------
# Default page size when ``search_corpus_documents`` is called without an
# explicit ``limit`` — enough rows for the agent to pick a file without
# flooding the context window.
CORPUS_FILE_SEARCH_DEFAULT_LIMIT = 25
# Hard cap that callers cannot exceed regardless of requested ``limit``.
CORPUS_FILE_SEARCH_MAX_LIMIT = 200


# ---------------------------------------------------------------------------
# Limits for the cross-corpus retrieval tool (``search_across_corpora``)
# ---------------------------------------------------------------------------
# Per-corpus hit count when the LLM omits ``k`` — small because results are
# returned for EVERY visible corpus in the group.
MULTI_CORPUS_SEARCH_DEFAULT_TOP_K = 5
# Hard per-corpus cap regardless of requested ``k``.
MULTI_CORPUS_SEARCH_MAX_TOP_K = 25
# Max member corpora searched in one call. Corpora beyond this cap are
# reported in the tool result (``corpora_truncated``) — never silently
# dropped.
MULTI_CORPUS_SEARCH_MAX_CORPORA = 20
# Per-hit content snippet cap. Dict-shaped tool results bypass the string
# truncation in ``PydanticAIToolWrapper``, so the tool bounds its own
# payload: 20 corpora x 25 hits x unbounded annotation text would flood the
# context window.
MULTI_CORPUS_SEARCH_SNIPPET_MAX_CHARS = 1_000


# ---------------------------------------------------------------------------
# Extract status strings exposed to agents
# ---------------------------------------------------------------------------
# ``Extract`` has three timestamp fields (``started``, ``finished``,
# ``error``) but no single ``status`` column, so ``_extract_status``
# synthesises one of these strings from the row. Keep these in sync with
# the human GraphQL surface — agents and humans should see the same
# vocabulary.
EXTRACT_STATUS_FAILED = "failed"
EXTRACT_STATUS_COMPLETED = "completed"
EXTRACT_STATUS_RUNNING = "running"
EXTRACT_STATUS_QUEUED = "queued"


# ---------------------------------------------------------------------------
# Analyzer ``input_schema`` size cap (in characters of the JSON dump)
# ---------------------------------------------------------------------------
# ``Analyzer.input_schema`` is a freeform ``JSONField`` populated from the
# analyzer's Python decorator and unbounded by the model. A poorly
# implemented analyzer can therefore register a 100 KB schema that would
# inflate the LLM's context window on every ``list_analyzers`` call.
# Schemas larger than this cap (measured as the length of the
# ``json.dumps`` output) are replaced with a placeholder; the LLM is
# instructed to call ``start_analysis`` (whose dispatch path validates
# the payload against the full schema task-side) to see them.
ANALYZER_INPUT_SCHEMA_MAX_INLINE_CHARS = 4_000


# ---------------------------------------------------------------------------
# Keys that must NOT be tunnelled in via ``analysis_input_data``
# ---------------------------------------------------------------------------
# ``run_task_name_analyzer`` spreads ``analysis_input_data`` directly into
# the analyzer task's keyword arguments via ``**(analysis_input_data or
# {})``. A crafted payload (including one assembled from adversarial
# document content via prompt injection) can therefore override the
# internal kwargs the task expects — most importantly ``analysis_id``
# and the corpus / document scoping. ``vetted_run_input``
# (``analyzer/services/run_input.py``) drops these before dispatch and logs a
# warning, on every surface that takes the input from a caller.
ANALYSIS_INPUT_DATA_RESERVED_KEYS = frozenset(
    {
        "analysis_id",
        "user_id",
        "corpus_id",
        "doc_id",
        "document_id",
        "document_ids",
        "analyzed_corpus_id",
        "analyzed_documents",
        "corpus_action",
        "corpus_action_id",
        "analyzer",
        "analyzer_id",
    }
)


# ---------------------------------------------------------------------------
# Tools that moderate, and what ``can_moderate`` is asked for each
# ---------------------------------------------------------------------------
MODERATION_TOOL_ACTIONS = {
    "delete_message": "soft_delete_message",
    "lock_thread": "lock",
    "unlock_thread": "unlock",
    "pin_thread": "pin",
    "unpin_thread": "unpin",
}
# Writing in a thread and moderating it has nothing to do with rights on the corpus. The
# service behind these decides about the thread (``ConversationService``).
THREAD_TOOLS = frozenset({*MODERATION_TOOL_ACTIONS, "add_thread_message"})

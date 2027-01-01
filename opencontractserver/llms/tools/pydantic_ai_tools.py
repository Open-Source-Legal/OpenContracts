"""Pydantic AI-specific tool implementations following latest syntax patterns."""

import inspect
import logging
from collections.abc import Awaitable, Iterable
from contextlib import nullcontext
from dataclasses import dataclass, replace
from functools import wraps
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Optional,
    Protocol,
    get_type_hints,
    runtime_checkable,
)

from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai.tools import RunContext

from opencontractserver.constants.context_guardrails import (
    CHARS_PER_TOKEN_ESTIMATE,
    COMPACTION_THRESHOLD_RATIO,
    DEFAULT_CONTEXT_WINDOW,
    MAX_TOOL_OUTPUT_CHARS,
)
from opencontractserver.constants.tools import (
    MODERATION_TOOL_ACTIONS,
    TOOL_ERROR_PREFIX,
)
from opencontractserver.llms.context_guardrails import (
    CompactionConfig,
    truncate_tool_output,
)
from opencontractserver.llms.exceptions import (
    AgentRunStopped,
    ToolConfirmationRequired,
)

# Imported for its type, used only in the ``on_in_run_shrink`` callback
# annotation. ``history_processors`` itself imports from
# ``context_guardrails`` only (no edge back into ``pydantic_ai_tools``), so
# there is no circular import to defer behind ``TYPE_CHECKING``.
from opencontractserver.llms.history_processors import InRunShrinkEvent
from opencontractserver.llms.tools.tool_factory import CoreTool
from opencontractserver.shared import refusals
from opencontractserver.shared.audit_actor import coming_by
from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization import not_found, refused
from opencontractserver.shared.services.authorization.corpus_actions import RunScope
from opencontractserver.shared.services.authorization.discussions import changed_by
from opencontractserver.types.enums import PermissionTypes

if TYPE_CHECKING:
    from opencontractserver.users.models import User

logger = logging.getLogger(__name__)


@runtime_checkable
class _AgentVectorStoreProto(Protocol):
    """Minimal protocol describing the vector-store handle PydanticAI agents need.

    Both ``CoreAnnotationVectorStore`` (used in some tests) and
    ``PydanticAIAnnotationVectorStore`` (the production wrapper) implement
    ``similarity_search``; that is the only attribute consumers of this
    handle reach for. Declaring a Protocol — instead of widening the field
    to ``Any`` — keeps callers honest and catches obvious misuses
    (e.g. passing a raw ``Document``) at type-check time, without forcing
    a circular import on the concrete vector-store classes.
    """

    async def similarity_search(
        self, query: str, *, k: int = ..., **kwargs: Any
    ) -> Any: ...


async def _check_user_permissions(
    ctx: "RunContext[PydanticAIDependencies]",
    *,
    require_write: bool = False,
    writes_corpus: bool = False,
    corpus_right: PermissionTypes | None = None,
) -> "User | None":
    """
    Validate current context READ and, for writer tools, the right to write.

    This is a defense-in-depth check that runs BEFORE any tool execution to
    ensure an agent cannot escalate beyond the calling user's permissions.
    Even if the consumer layer has a bug, tools won't leak data.

    Performance Note:
        This function intentionally does NOT cache permission results. Each tool
        call triggers fresh DB queries to ensure we catch permission revocations
        that occur mid-session (e.g., admin removes user's access while they're
        chatting). The security benefit of detecting revoked permissions in
        real-time requires fresh queries on each invocation.

        Tests verify this behavior:
        - test_pe4_4_permission_revoked_mid_session_blocks_next_call
        - test_pe4_5_document_made_private_mid_session

    Args:
        ctx: The RunContext containing PydanticAIDependencies with user/resource IDs
        require_write: Require the same right that factory filtering asks for.
        writes_corpus: The tool writes in the corpus, not only the document.
        corpus_right: For a tool that writes in the corpus alone, what it takes
            there (``CoreTool.corpus_right``).

    Raises:
        PermissionError: If current READ or the right to write is missing
    """
    from asgiref.sync import sync_to_async

    deps = ctx.deps
    if require_write and (
        deps is None
        or deps.user_id is None
        or (deps.document_id is None and deps.corpus_id is None)
    ):
        raise PermissionError("Write tools require an actor and resource context")
    if deps is None:
        return None  # No context = no check (shouldn't happen in practice)

    user_id = deps.user_id
    document_id = deps.document_id
    corpus_id = deps.corpus_id

    # Import here to avoid circular imports and keep this check optional
    from django.contrib.auth import get_user_model
    from django.contrib.auth.models import AnonymousUser

    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document

    User = get_user_model()

    if user_id is None:
        # Anonymous user - only allow what a visitor can read
        # (Should already be validated at consumer layer, but double-check)
        visitor_can = sync_to_async(BaseService.user_has)
        if document_id is not None:
            try:
                doc = await Document.objects.aget(pk=document_id)
                if not await visitor_can(doc, AnonymousUser(), PermissionTypes.READ):
                    logger.warning(
                        f"Anonymous tool access denied to private document {document_id}"
                    )
                    raise PermissionError("Anonymous access denied to private document")
            except Document.DoesNotExist:
                raise PermissionError(f"Document {document_id} not found")

        if corpus_id is not None:
            try:
                corpus = await Corpus.objects.aget(pk=corpus_id)
                if not await visitor_can(corpus, AnonymousUser(), PermissionTypes.READ):
                    logger.warning(
                        f"Anonymous tool access denied to private corpus {corpus_id}"
                    )
                    raise PermissionError("Anonymous access denied to private corpus")
            except Corpus.DoesNotExist:
                raise PermissionError(f"Corpus {corpus_id} not found")
        return None

    # Authenticated user - check actual permissions
    try:
        user = await User.objects.aget(pk=user_id)
    except User.DoesNotExist:
        raise PermissionError(f"User {user_id} not found")

    if not user.is_active:
        raise PermissionError("User is inactive")

    if document_id is not None:
        has_perm = await sync_to_async(BaseService.is_readable)(
            Document, document_id, user
        )
        if not has_perm:
            logger.warning(
                f"User {user_id} tool access denied - lacks READ on document {document_id}"
            )
            raise PermissionError(
                f"User {user_id} lacks READ permission on document {document_id}"
            )

    if corpus_id is not None:
        has_perm = await sync_to_async(BaseService.is_readable)(Corpus, corpus_id, user)
        if not has_perm:
            logger.warning(
                f"User {user_id} tool access denied - lacks READ on corpus {corpus_id}"
            )
            raise PermissionError(
                f"User {user_id} lacks READ permission on corpus {corpus_id}"
            )

    if require_write:
        # Use the same rights as factory filtering, with current grants.
        # Approval confirms this call; it does not authorize it.
        needed: list[tuple[Any, int | None, PermissionTypes]] = []
        if corpus_right is not None:
            needed.append((Corpus, corpus_id, corpus_right))
        else:
            needed.append(
                (Document, document_id, PermissionTypes.CRUD)
                if document_id is not None
                else (Corpus, corpus_id, PermissionTypes.CRUD)
            )
            # A document agent also carries its corpus. What it adds there takes
            # both permissions, the same as writing through any other surface.
            if writes_corpus and document_id is not None and corpus_id is not None:
                needed.append((Corpus, corpus_id, PermissionTypes.UPDATE))
        for model, resource_id, permission in needed:
            resource = await sync_to_async(BaseService.get_or_none)(
                model, resource_id, user, permission
            )
            if resource is None:
                raise PermissionError(
                    f"User {user_id} lacks WRITE permission on "
                    f"{model.__name__} {resource_id}"
                )

    return user


def _record_target(user: Any, model: Any, pks: Iterable[int], *, writes: bool) -> None:
    """The audit trail gets what a tool named and may not touch from where it runs.

    That may be a row that the person could open elsewhere. Only one that they cannot read
    is a refused read. A refused write counts all the same.
    """
    for pk in pks:
        if writes:
            refused(user, model, PermissionTypes.UPDATE, pk=pk, in_any_case=True)
        else:
            not_found(user, model, pk)


async def _check_target_permissions(
    ctx: "RunContext[PydanticAIDependencies]",
    user: "User | None",
    parameters: dict[str, Any],
    *,
    tool: CoreTool,
) -> None:
    """Check selected targets using this invocation's actor and model rules.

    Writers require target CRUD, and moderators the power to moderate the thread. What
    writes in the corpus alone keeps its service-owned write gate. ask_document retains
    its corpus/group selection.
    Graph-navigation aliases and analysis/extract selectors also remain
    service-owned. Thread reads and posting use model READ.

    An unattended run (``deps.run_scope``) is further held to its own corpus,
    moderation targets included.
    """
    from asgiref.sync import sync_to_async

    from opencontractserver.agents.models import AgentConfiguration
    from opencontractserver.annotations.models import Annotation, Note
    from opencontractserver.conversations.models import ChatMessage, Conversation
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document

    require_write = tool.writes_document

    def require_targets(model, ids):
        need = [("READ", PermissionTypes.READ)]
        if require_write and model in (Document, Corpus, Annotation, Note):
            need.append(("WRITE", PermissionTypes.CRUD))
        for name, action in need:
            if BaseService.get_all_or_none(model, ids, user, action) is None:
                raise PermissionError(
                    f"{name} denied for selected {model.__name__} target"
                )

    scope = getattr(ctx.deps, "run_scope", None)
    if scope is not None:
        if not scope.allows_tool(tool.name) or (
            parameters.get("corpus_group") and not scope.is_installers_own
        ):
            if tool.requires_write_permission:
                await sync_to_async(_record_target)(
                    user, Corpus, [scope.corpus_id], writes=True
                )
            raise PermissionError("This run is limited to its own corpus")
        if parameters.get("include_deleted"):
            raise PermissionError("An unattended run cannot include deleted items")

    def require_scope(model, ids):
        if scope is not None and not scope.covers(model, ids):
            _record_target(user, model, ids, writes=tool.requires_write_permission)
            raise PermissionError(
                f"Selected {model.__name__} target is outside this run's corpus"
            )

    def selected_ids(names):
        ids: set[int] = set()
        for name in names:
            value = parameters.get(name)
            if value is not None:
                ids.update(
                    int(pk)
                    for pk in (value if isinstance(value, (list, tuple)) else [value])
                )
        return ids

    def require_moderator(model, pk, action):
        row = model.objects.filter(pk=pk).first()
        thread = getattr(row, "conversation", row)
        message = None if row is thread else row
        if (
            thread is None
            or user is None
            or not thread.can_moderate(user, action, message)
        ):
            if row is not None:
                refused(user, row, changed_by(action))
            raise PermissionError("Only a moderator of the thread can do this")

    if scope is not None:
        # The model checks below leave some tools to their services. None of
        # those services know the run is confined, so ask here for every tool.
        for model, id_parameters in (
            (Document, ("document_id", "document_ids", "target_document_id")),
            (Corpus, ("corpus_id",)),
            (Annotation, ("annotation_id", "annotation_ids")),
            (Note, ("note_id",)),
            (Conversation, ("thread_id",)),
            (ChatMessage, ("message_id",)),
        ):
            ids = selected_ids(id_parameters)
            if ids:
                await sync_to_async(require_scope)(model, ids)

    targets: list[tuple[Any, tuple[str, ...], int | None]] = [
        (Document, ("document_id",), getattr(ctx.deps, "document_id", None)),
        (Corpus, ("corpus_id",), getattr(ctx.deps, "corpus_id", None)),
        (Annotation, ("annotation_id", "annotation_ids"), None),
        (Note, ("note_id",), None),
        # Who a posted message says it is from. A run posts as its own agent.
        (
            AgentConfiguration,
            ("agent_config_id",),
            getattr(scope, "agent_config_id", None),
        ),
    ]
    moderation = MODERATION_TOOL_ACTIONS.get(tool.name)
    for model, name in ((Conversation, "thread_id"), (ChatMessage, "message_id")):
        if moderation is None:
            targets.append((model, (name,), None))
            continue
        for pk in selected_ids((name,)):
            await sync_to_async(require_moderator)(model, pk, moderation)
    # A typed reference (``entity_type`` + ``entity_id``) names its model in a
    # sibling parameter, so no fixed parameter name above can cover it.
    typed = {
        "annotation": Annotation,
        "corpus": Corpus,
        "document": Document,
        "conversation": Conversation,
    }.get(str(parameters.get("entity_type")))
    if typed is not None:
        targets.append((typed, ("entity_id",), None))
    for model, names, admitted_id in targets:
        if (
            model is Document
            and not require_write
            and tool.name
            in (
                "ask_document",
                "get_document_references",
                "find_documents_citing",
            )
        ):
            continue  # These tools own scoped selection and denial results.
        ids = selected_ids(names)
        # Bound context already passed its existing READ/WRITE rules.
        if admitted_id is not None:
            ids.discard(admitted_id)
        if ids:
            if scope is not None and names == ("entity_id",):
                await sync_to_async(require_scope)(model, ids)
            await sync_to_async(require_targets)(model, ids)


def _foreign_ids(ctx: Any, parameters: dict[str, Any]) -> dict[str, tuple[int, int]]:
    """``document_id`` and ``corpus_id`` where a call names another than its context:
    the one it names, and the one it has."""
    found = {}
    for name in ("document_id", "corpus_id"):
        named, bound = parameters.get(name), getattr(ctx.deps, name, None)
        if named is not None and bound is not None and int(named) != int(bound):
            found[name] = int(named), int(bound)
    return found


def _validate_resource_id_params(
    ctx: "RunContext[PydanticAIDependencies]",
    **kwargs,
) -> None:
    """
    Validate that any document_id or corpus_id parameters match the context.

    This is a defense-in-depth check that prevents tools from being called
    with different resource IDs than what the agent has permission for.
    The LLM could potentially be prompted to access a different document
    via prompt injection; this check prevents such escalation.

    Args:
        ctx: The RunContext containing PydanticAIDependencies
        **kwargs: Tool keyword arguments to validate

    Raises:
        PermissionError: If document_id or corpus_id params don't match context
    """
    for name, (named, bound) in _foreign_ids(ctx, kwargs).items():
        logger.warning(
            f"Tool called with {name}={named} but context has {name}={bound} - "
            "potential permission bypass attempt"
        )
        raise PermissionError(
            f"{name} parameter ({named}) does not match "
            f"context {name.removesuffix('_id')} ({bound})"
        )


def _record_foreign_ids(
    ctx: Any, user: Any, parameters: dict[str, Any], *, writes: bool
) -> None:
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document

    models = {"document_id": Document, "corpus_id": Corpus}
    for name, (named, _) in _foreign_ids(ctx, parameters).items():
        _record_target(user, models[name], [named], writes=writes)


class PydanticAIToolMetadata(BaseModel):
    """Pydantic model for tool metadata."""

    name: str = Field(..., description="The name of the tool")
    description: str = Field(..., description="Description of what the tool does")
    parameters: dict[str, Any] = Field(
        default_factory=dict, description="Tool parameter schema"
    )


class PydanticAIDependencies(BaseModel):
    """
    Default dependencies for PydanticAI tools and agents.
    This class is used as the `deps_type` for PydanticAI Agents
    and for typing the `RunContext` in tools.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    user_id: Optional[int] = Field(default=None, description="Current user ID")
    document_id: Optional[int] = Field(default=None, description="Current document ID")
    corpus_id: Optional[int] = Field(default=None, description="Current corpus ID")
    # Populated by the corpus agent factory when the agent is bound to a
    # conversation. Tools that need to associate a long-running job with
    # the originating chat (e.g. ``astart_deep_research``) read it from
    # here rather than trusting an LLM-provided value.
    conversation_id: Optional[int] = Field(
        default=None,
        description="Conversation ID this agent is currently bound to (if any)",
    )
    # Typed as a Protocol (not the concrete classes) to avoid the circular
    # import between ``opencontractserver.llms.tools.pydantic_ai_tools`` and
    # ``opencontractserver.llms.vector_stores.pydantic_ai_vector_stores``.
    # The Protocol still surfaces real type errors if callers inject the
    # wrong object — see ``_AgentVectorStoreProto`` above.
    vector_store: Optional[_AgentVectorStoreProto] = Field(
        default=None, description="Vector store instance"
    )

    # Optional hook so tools can surface nested stream events to the
    # application layer (e.g. WebSocket) while a call is running.
    stream_observer: Optional[Callable[[Any], Awaitable[None]]] = Field(
        default=None,
        description="Side-channel callback that receives UnifiedStreamEvent objects",
    )

    # Telemetry sink for in-run HistoryProcessor shrinks. The processor in
    # ``opencontractserver.llms.history_processors`` calls this synchronously
    # (it is invoked inside pydantic-ai's request-prep path, which is async,
    # but the callback itself must be sync so it can be safely called from
    # the request hot path without spawning a task). The callable receives
    # a single ``InRunShrinkEvent`` instance (see history_processors.py).
    # Set by ``PydanticAICoreAgent._stream_core`` when streaming; left as
    # ``None`` for non-streaming chats (which get log-only telemetry).
    on_in_run_shrink: Optional[Callable[[InRunShrinkEvent], None]] = Field(
        default=None,
        description=(
            "Side-channel callback invoked when the in-run HistoryProcessor "
            "shrinks the message history. Receives an InRunShrinkEvent."
        ),
    )

    # Flag to bypass tool approval gates for automated/pre-authorized execution
    # Used by agent-based corpus actions where tools are pre-authorized
    skip_approval_gate: bool = Field(
        default=False,
        description="If True, skip approval prompts for all tools in this agent",
    )

    # Set for unattended runs only. Confines the tools to the triggering corpus.
    run_scope: Optional[RunScope] = Field(
        default=None,
        description="What an unattended run may reach; None for a user's own chat",
    )

    # Per-agent tool output truncation limit.  Populated from
    # CompactionConfig.max_tool_output_chars at agent construction time.
    # NOTE: Only PydanticAIDocumentAgent and PydanticAICorpusAgent currently
    # propagate config.compaction.max_tool_output_chars here. Other
    # construction sites rely on this default. Wire through
    # AgentConfig.compaction if per-agent override is needed elsewhere.
    max_tool_output_chars: int = Field(
        default=MAX_TOOL_OUTPUT_CHARS,
        description="Maximum characters for tool output before truncation",
    )

    # Per-run citation accumulator.  Retrieval tools (similarity_search,
    # search_exact_text_as_sources, load_annotation_window, ...) append the
    # real Annotation PKs they return here so callers can link them to the
    # owning object after the agent run completes (e.g. ``Datacell.sources``
    # for extraction, ``ChatMessage.source_annotations`` for chat).
    # Synthetic / negative IDs produced by ad-hoc match tools MUST NOT be
    # appended.  Duplicates are allowed; callers dedupe.
    retrieved_annotation_ids: list[int] = Field(
        default_factory=list,
        description=(
            "Annotation IDs returned by retrieval tools during this run. "
            "Populated by tool implementations; consumed by the caller "
            "to link citations to the owning object."
        ),
    )

    # ------------------------------------------------------------------
    # Context-budget snapshot
    # ------------------------------------------------------------------
    # Refreshed at the start of each turn from the result of
    # ``_get_message_history()``.  Lets tools (e.g. ``load_document_text``)
    # size their returns to the agent's actual remaining budget instead of
    # blindly chunking at a fixed character count.
    #
    # The snapshot is stale within a turn — every tool result the agent
    # consumes shrinks the real budget but does not update these fields.
    # Tools should apply a generous safety margin (see
    # ``recommended_chunk_chars`` below) rather than treating these as
    # exact figures.
    model_name: Optional[str] = Field(
        default=None,
        description="LLM model identifier used for context-window lookup.",
    )
    context_window_tokens: int = Field(
        default=DEFAULT_CONTEXT_WINDOW,
        description="Total context window of the underlying model in tokens.",
    )
    estimated_used_tokens: int = Field(
        default=0,
        description=(
            "Estimated tokens already consumed by system prompt + history "
            "for the current turn (snapshot at turn start)."
        ),
    )
    compaction_threshold_ratio: float = Field(
        default=COMPACTION_THRESHOLD_RATIO,
        description=(
            "Fraction of the context window at which compaction triggers. "
            "Tools should target a budget below this to avoid forcing "
            "compaction on the next turn."
        ),
    )

    # Full per-agent compaction configuration. The processor in
    # ``opencontractserver.llms.history_processors`` reads its in-run
    # knobs (in_run_enabled, in_run_keep_recent_pairs, ...) from this
    # field. Defaults to ``CompactionConfig()`` so the production
    # defaults from ``constants/context_guardrails.py`` apply when no
    # caller-supplied config is propagated. ``PydanticAICoreAgent``
    # subclasses copy ``AgentConfig.compaction`` here at construction
    # time (see ``_apply_context_budget``).
    compaction: CompactionConfig = Field(
        default_factory=CompactionConfig,
        description=(
            "Full per-agent CompactionConfig; the in-run "
            "HistoryProcessor reads its knobs from this field."
        ),
    )

    # Per-turn running tally of characters returned by *implicit* (no-end)
    # ``load_document_text`` calls. Reset by ``_refresh_context_budget`` at
    # the start of each turn. Lets the second/third implicit call back off
    # against a budget that already accounts for what earlier calls in the
    # same turn consumed — without this counter every implicit call sees the
    # same fresh ``recommended_chunk_chars()`` snapshot and could keep
    # returning an equally-large chunk.
    #
    # SCOPE: this is a *partial* in-turn drift correction. Only implicit
    # ``load_document_text`` calls feed the tally — other heavy tool
    # outputs (vector-search results, annotation lists, image data) also
    # consume the model's remaining headroom but are NOT tracked here.
    # Anyone adding another budget-aware tool that should back off
    # proportionally across calls in the same turn must either reuse this
    # field (rename it first if the scope broadens) or introduce a sibling
    # tally and fold both into ``recommended_chunk_chars``. The narrow
    # scope is deliberate — implicit ``load_document_text`` is the dominant
    # source of in-turn drift on whole-document tasks.
    turn_implicit_doc_text_chars: int = Field(
        default=0,
        description=(
            "Per-turn running tally of characters returned by implicit "
            "(no-end) load_document_text calls; reset by the agent at "
            "the start of each turn. Partial coverage — does not track "
            "other heavy tool outputs (vector search, annotations)."
        ),
    )

    # Guards against the large-chunk warning firing on every implicit call
    # during fresh large-context sessions (where recommended >> warn_threshold
    # right from turn 1). Reset by _refresh_context_budget at the start of
    # each turn so the diagnostic still fires once per turn if appropriate.
    large_chunk_warning_emitted_this_turn: bool = Field(
        default=False,
        description=(
            "True after the large-implicit-chunk warning has been emitted "
            "once this turn; prevents repeated warnings when the model has "
            "a large context window and the recommended chunk is always big."
        ),
    )

    def remaining_tokens_until_compaction(self) -> int:
        """Tokens still available before the compaction threshold trips.

        Returns ``0`` when the snapshot already exceeds the threshold —
        callers should treat this as "load nothing further" rather than
        proceeding speculatively.
        """
        threshold = int(self.context_window_tokens * self.compaction_threshold_ratio)
        return max(0, threshold - self.estimated_used_tokens)

    def recommended_chunk_chars(self, *, reserve_ratio: float = 0.25) -> int:
        """Suggest a character budget for the next document-text load.

        Computes ``remaining_tokens_until_compaction`` minus a reservation
        for the assistant's own response and per-turn slop, then converts
        from tokens to characters using
        :data:`CHARS_PER_TOKEN_ESTIMATE`.

        ``reserve_ratio`` defaults to 0.25 so that 75% of the remaining
        budget is offered to the next chunk — leaving room for the model's
        reasoning/answer and for the ~10% over-estimation built into
        :func:`estimate_token_count`.

        Returns ``0`` when the snapshot is already at or beyond the
        compaction threshold; callers should fall back to a small
        minimum (or skip the load entirely) in that case.

        ``reserve_ratio`` is clamped to ``[0.0, 1.0]``. Values outside
        that range emit a ``logger.warning`` so a caller passing e.g.
        ``1.5`` (which silently yields a 0-char budget after clamping)
        gets a diagnostic instead of an unexplained empty slice.
        """
        if not 0.0 <= reserve_ratio <= 1.0:
            logger.warning(
                "recommended_chunk_chars: reserve_ratio=%r is outside "
                "[0.0, 1.0] and will be clamped. Pass a value in range "
                "to silence this warning.",
                reserve_ratio,
            )
        remaining = self.remaining_tokens_until_compaction()
        usable_tokens = int(remaining * (1.0 - max(0.0, min(reserve_ratio, 1.0))))
        return max(0, int(usable_tokens * CHARS_PER_TOKEN_ESTIMATE))


@dataclass
class ApprovedCall:
    """One tool call that a person approved. The tool gets it as its context.

    The tool calls ``start`` when it has made its checks and begins. Until then nothing
    has happened, and the person can be asked again. After that they cannot.
    """

    name: str
    arguments: dict[str, Any]
    tool_call_id: str | None = None
    deps: PydanticAIDependencies | None = None
    started: bool = False

    def start(self) -> None:
        self.started = True


def tool_error(name: str, error: object) -> str:
    """What the model is told when a tool did not work, so that it can say so."""
    return (
        f"{TOOL_ERROR_PREFIX} {name} failed: {error}. "
        "Please inform the user and suggest alternatives."
    )


class PydanticAIToolWrapper:
    """Modern Pydantic AI tool wrapper following latest patterns."""

    def __init__(
        self,
        core_tool: CoreTool,
        inject_params: dict[str, Any] | None = None,
    ):
        """Initialize the wrapper.

        Args:
            core_tool: The CoreTool instance to wrap
            inject_params: Parameters to automatically inject at execution time,
                hiding them from the LLM's view of the tool schema. This is used
                for context-bound values like document_id or corpus_id that should
                be deterministic (set by the system) rather than chosen by the LLM.
                Maps parameter name -> value to inject.
                Example: {"document_id": 123, "corpus_id": 456}
        """
        # Fail fast: reject sync functions before mutating any state.
        if not inspect.iscoroutinefunction(core_tool.function):
            raise TypeError(
                f"Tool {core_tool.name!r} must be an async function. "
                f"PydanticAIToolWrapper does NOT wrap sync functions in a "
                f"thread pool — sync ORM calls will raise "
                f"SynchronousOnlyOperation. Convert this tool to async."
            )

        self.core_tool = core_tool
        self.inject_params = inject_params or {}
        self._metadata = PydanticAIToolMetadata(
            name=core_tool.name,
            description=core_tool.description,
            parameters=core_tool.parameters,
        )

        # Create a properly typed wrapper function for PydanticAI
        self._wrapped_function = self._create_pydantic_ai_compatible_function()

    @property
    def callable_function(self) -> Callable:
        """The PydanticAI-compatible callable tool function."""
        return self._wrapped_function

    def to_dict(self) -> dict:
        return {
            "function": {
                "name": self.name,
                "description": self.description,
            },
            "name": self.name,
            "description": self.description,
        }

    def _create_pydantic_ai_compatible_function(self) -> Callable:
        """Create a PydanticAI-compatible async function with RunContext as first parameter."""
        original_func = self.core_tool.function
        func_name = self.core_tool.name

        # Get original function signature
        sig = inspect.signature(original_func)

        # Create new parameters list with RunContext as first parameter
        new_params = [
            inspect.Parameter(
                "ctx",
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                annotation=RunContext[PydanticAIDependencies],
            )
        ]

        # Add original parameters, EXCLUDING:
        # - 'self'/'cls' (method artifacts)
        # - Parameters in inject_params (hidden from LLM, auto-injected at runtime)
        for param_name, param in sig.parameters.items():
            if (
                param_name not in ["self", "cls"]
                and param_name not in self.inject_params
            ):
                new_params.append(param)

        # Create new signature (LLM will only see non-injected params)
        new_sig = sig.replace(parameters=new_params)

        # ------------------------------------------------------------------
        # Helper that raises veto-gate exception when required.
        # ------------------------------------------------------------------

        def _maybe_raise(ctx: RunContext[PydanticAIDependencies], *a, **kw):
            """Raise ToolConfirmationRequired if this CoreTool needs approval."""
            # Check if approval is bypassed via deps (for automated corpus actions)
            skip_approval = (
                getattr(ctx.deps, "skip_approval_gate", False) if ctx.deps else False
            )
            if self.core_tool.requires_approval and not skip_approval:
                bound = inspect.signature(original_func).bind(*a, **kw)
                bound.apply_defaults()

                # Make arguments JSON-serialisable to avoid DB/JSONField errors.
                def _serialise(obj):
                    """Return JSON-friendly version of *obj* for metadata storage."""
                    if isinstance(obj, (str, int, float, bool)) or obj is None:
                        return obj
                    if hasattr(obj, "model_dump"):
                        return obj.model_dump()
                    if isinstance(obj, list):
                        return [_serialise(o) for o in obj]
                    if isinstance(obj, tuple):
                        return tuple(_serialise(o) for o in obj)
                    if isinstance(obj, dict):
                        return {k: _serialise(v) for k, v in obj.items()}
                    # Fallback – string representation
                    return str(obj)

                serialised_args = {k: _serialise(v) for k, v in bound.arguments.items()}

                # pydantic-ai attaches a unique tool_call_id to the context
                tool_call_id = getattr(ctx, "tool_call_id", None)

                raise ToolConfirmationRequired(
                    tool_name=self.core_tool.name,
                    tool_args=serialised_args,
                    tool_call_id=tool_call_id,
                )

        # ------------------------------------------------------------------

        # Defense-in-depth: async check already performed in __init__
        # before any state is mutated.  Use an explicit guard rather than
        # assert, which is stripped under python -O.
        if not inspect.iscoroutinefunction(original_func):
            raise RuntimeError(
                f"Tool {func_name!r} is not async — this should have been "
                f"caught in __init__."
            )

        from asgiref.sync import sync_to_async

        async def async_wrapper(
            ctx: RunContext[PydanticAIDependencies], *args, **kwargs
        ):
            """Name the tool to the audit trail. What one that writes does not find is
            a refused write, unless it succeeds or stops to ask."""
            writes = self.core_tool.requires_write_permission
            with (
                coming_by("agent", func_name),
                refusals.writing() if writes else nullcontext() as write,
            ):
                failed = True
                try:
                    result, failed = await checked_call(ctx, *args, **kwargs)
                    return result
                except (AgentRunStopped, ToolConfirmationRequired):
                    failed = False
                    raise
                finally:
                    if write is not None:
                        write.is_refused = failed

        async def checked_call(
            ctx: RunContext[PydanticAIDependencies], *args, **kwargs
        ) -> tuple[Any, bool]:
            """The answer for the model, and whether it is an error."""
            # Inject context-bound parameters before any other processing.
            # These params are hidden from the LLM and set deterministically.
            for param_name, value in self.inject_params.items():
                kwargs[param_name] = value

            try:
                # Context and selected-target authorization precede approval/body.
                if self.core_tool.requires_write_permission:
                    user = await _check_user_permissions(
                        ctx,
                        require_write=True,
                        writes_corpus=self.core_tool.writes_corpus,
                        corpus_right=self.core_tool.corpus_right,
                    )
                else:
                    user = await _check_user_permissions(ctx)

                bound = sig.bind(*args, **kwargs)
                bound.apply_defaults()
                # BoundArguments nests forwarded **kwargs; retain their flat
                # resource keys alongside explicit positional/default values.
                parameters = {**kwargs, **bound.arguments}
                if _foreign_ids(ctx, parameters):
                    await sync_to_async(_record_foreign_ids)(
                        ctx,
                        user,
                        parameters,
                        writes=self.core_tool.requires_write_permission,
                    )
                _validate_resource_id_params(ctx, **parameters)
                await _check_target_permissions(
                    ctx,
                    user,
                    parameters,
                    tool=self.core_tool,
                )

                _maybe_raise(ctx, *args, **kwargs)

                if isinstance(ctx, ApprovedCall):
                    ctx.start()
                result = await original_func(*args, **kwargs)
                # Apply tool output truncation to prevent oversized
                # returns from bloating the conversation context.
                if isinstance(result, str):
                    max_chars = ctx.deps.max_tool_output_chars
                    result = truncate_tool_output(result, max_chars=max_chars)
                return result, False
            except (AgentRunStopped, PermissionError, ToolConfirmationRequired):
                # Stop, security and approval exceptions must propagate to the
                # agent loop so they can be handled at the framework level.
                raise
            except Exception as e:
                # Operational errors (bad input, missing data, network
                # failures, etc.) are caught and returned as a descriptive
                # string so the LLM can inform the user gracefully instead
                # of crashing the entire agent loop.  See issue #820.
                logger.error(f"Error in tool {func_name}: {e}")
                return tool_error(func_name, e), True

        # Set proper metadata
        async_wrapper.__name__ = func_name
        async_wrapper.__doc__ = original_func.__doc__ or self._metadata.description
        async_wrapper.__signature__ = new_sig  # type: ignore[attr-defined]
        # Ensure the injected ``ctx`` parameter has a proper annotation so
        # that Pydantic-AI's `_takes_ctx` helper can detect it.
        _anns = {
            k: v
            for k, v in getattr(original_func, "__annotations__", {}).items()
            if k not in self.inject_params
        }
        _anns.setdefault("ctx", RunContext[PydanticAIDependencies])
        async_wrapper.__annotations__ = _anns
        # Attach reference to the wrapper for approval checking
        async_wrapper._pydantic_ai_wrapper = self  # type: ignore[attr-defined]
        async_wrapper.core_tool = self.core_tool  # type: ignore[attr-defined]
        # Attach requires_approval directly for easy access by _check_tool_requires_approval
        async_wrapper.requires_approval = self.core_tool.requires_approval  # type: ignore[attr-defined]
        return async_wrapper

    @property
    def name(self) -> str:
        """Get the tool name."""
        return self._metadata.name

    @property
    def description(self) -> str:
        """Get the tool description."""
        return self._metadata.description

    @property
    def metadata(self) -> PydanticAIToolMetadata:
        """Get the tool metadata."""
        return self._metadata

    def __call__(self, *args, **kwargs) -> Any:
        """Make the wrapper callable."""
        return self._wrapped_function(*args, **kwargs)

    def get_tool_definition(self) -> dict[str, Any]:
        """Get the tool definition for PydanticAI agent registration.

        Returns:
            Dictionary containing tool function and metadata
        """
        return {
            "function": self._wrapped_function,
            "name": self.name,
            "description": self.description,
        }

    def __repr__(self) -> str:
        """String representation."""
        return f"PydanticAIToolWrapper(name='{self.name}', description='{self.description[:50]}...')"


def asks_first(tool: Callable) -> Callable:
    """``tool``, which asks a person before every call. ``asks_if_marked`` tells it from
    one that always does."""
    if getattr(tool, "requires_approval", False):
        return tool
    wrapper = getattr(tool, "_pydantic_ai_wrapper", None)
    if isinstance(wrapper, PydanticAIToolWrapper):
        marked = PydanticAIToolWrapper(
            replace(wrapper.core_tool, requires_approval=True),
            inject_params=wrapper.inject_params,
        ).callable_function
        marked.asks_if_marked = True  # type: ignore[attr-defined]
        return marked

    # The search of an agent works on its context, without a wrapper.
    @wraps(tool)
    async def ask(ctx: RunContext[PydanticAIDependencies], *args, **kwargs):
        if not ctx.deps.skip_approval_gate:
            bound = inspect.signature(tool).bind(ctx, *args, **kwargs)
            _, *arguments = bound.arguments.items()
            raise ToolConfirmationRequired(
                tool.__name__, dict(arguments), getattr(ctx, "tool_call_id", None)
            )
        return await tool(ctx, *args, **kwargs)

    ask.requires_approval = ask.asks_if_marked = True  # type: ignore[attr-defined]
    return ask


class PydanticAIToolFactory:
    """Modern factory for creating Pydantic AI compatible tools."""

    @staticmethod
    def create_tools(core_tools: list[CoreTool]) -> list[Callable]:
        """Convert a list of CoreTools to modern Pydantic AI callable tools.

        Args:
            core_tools: List of CoreTool instances

        Returns:
            List of PydanticAI-compatible callable functions
        """
        return [PydanticAIToolFactory.create_tool(tool) for tool in core_tools]

    @staticmethod
    def create_tool(
        core_tool: CoreTool,
        inject_params: dict[str, Any] | None = None,
    ) -> Callable:
        """Convert a single CoreTool to a modern Pydantic AI callable tool.

        Args:
            core_tool: CoreTool instance
            inject_params: Parameters to auto-inject at execution time, hiding them
                from the LLM. Used for context-bound values like document_id.
                Example: {"document_id": 123}

        Returns:
            PydanticAI-compatible callable function
        """
        return PydanticAIToolWrapper(
            core_tool, inject_params=inject_params
        ).callable_function

    @staticmethod
    def from_function(
        func: Callable,
        name: Optional[str] = None,
        description: Optional[str] = None,
        parameter_descriptions: Optional[dict[str, str]] = None,
        *,
        requires_approval: bool = False,
        requires_corpus: bool = False,
        requires_write_permission: bool = False,
        inject_params: dict[str, Any] | None = None,
    ) -> Callable:
        """Create a PydanticAI-compatible callable tool directly from a Python function.

        Args:
            func: Python function to wrap
            name: Optional custom name
            description: Optional custom description
            parameter_descriptions: Optional parameter descriptions
            requires_approval: Whether the tool requires approval
            requires_corpus: Whether the tool requires a corpus_id to function
            requires_write_permission: Whether the tool performs write operations
            inject_params: Parameters to auto-inject at execution time, hiding them
                from the LLM. Used for context-bound values like document_id that
                should be deterministic. Maps param name -> value to inject.
                Example: {"document_id": 123}

        Returns:
            PydanticAI-compatible callable function
        """
        core_tool = CoreTool.from_function(
            func=func,
            name=name,
            description=description,
            parameter_descriptions=parameter_descriptions,
            requires_approval=requires_approval,
            requires_corpus=requires_corpus,
            requires_write_permission=requires_write_permission,
        )
        return PydanticAIToolWrapper(
            core_tool, inject_params=inject_params
        ).callable_function

    @staticmethod
    def create_tool_registry(core_tools: list[CoreTool]) -> dict[str, Callable]:
        """Create a registry of PydanticAI-compatible callable tools by name.

        Args:
            core_tools: List of CoreTool instances

        Returns:
            Dictionary mapping tool names to PydanticAI-compatible callable functions
        """
        return {
            tool.name: PydanticAIToolFactory.create_tool(tool) for tool in core_tools
        }

    @staticmethod
    def create_typed_tool_from_function(
        func: Callable,
        name: Optional[str] = None,
        description: Optional[str] = None,
    ) -> Callable:
        """Create a fully typed Pydantic AI callable tool using function annotations.

        This method leverages Python type hints to create better tool schemas.

        Args:
            func: Python function with proper type hints
            name: Optional custom name
            description: Optional custom description

        Returns:
            PydanticAI-compatible callable function with enhanced type information
        """
        # Extract type hints
        type_hints = get_type_hints(func)
        sig = inspect.signature(func)

        # Build parameter descriptions from type hints
        parameter_descriptions = {}
        for param_name, param in sig.parameters.items():
            if param_name in type_hints:
                type_hint = type_hints[param_name]
                parameter_descriptions[param_name] = f"Parameter of type {type_hint}"

        return PydanticAIToolFactory.from_function(
            func=func,
            name=name,
            description=description,
            parameter_descriptions=parameter_descriptions,
            requires_corpus=False,
        )


def pydantic_ai_tool(
    name: Optional[str] = None,
    description: Optional[str] = None,
    parameter_descriptions: Optional[dict[str, str]] = None,
) -> Callable[[Callable], Callable]:
    """Decorator to create Pydantic AI compatible callable tools.

    Args:
        name: Optional custom name for the tool
        description: Optional description of the tool
        parameter_descriptions: Optional parameter descriptions

    Returns:
        Decorator function that transforms a function into a PydanticAI-compatible callable tool

    Example:
        @pydantic_ai_tool(description="Extract dates from text")
        async def extract_dates(text: str) -> List[str]: # Note: ctx is added by the wrapper
            '''Extract all dates from the given text.'''
            # Implementation here
            return ["2024-01-01", "2024-12-31"]
    """

    def decorator(func: Callable) -> Callable:
        """Inner decorator that wraps the function."""
        return PydanticAIToolFactory.from_function(
            func=func,
            name=name,
            description=description,
            parameter_descriptions=parameter_descriptions,
            requires_corpus=False,
        )

    return decorator


def create_pydantic_ai_tool_from_func(
    func: Callable,
    name: Optional[str] = None,
    description: Optional[str] = None,
    parameter_descriptions: Optional[dict[str, str]] = None,
) -> Callable:
    """Create a PydanticAI-compatible callable tool from a function.

    Args:
        func: Python function to wrap
        name: Optional custom name
        description: Optional custom description
        parameter_descriptions: Optional parameter descriptions

    Returns:
        PydanticAI-compatible callable function
    """
    return PydanticAIToolFactory.from_function(
        func=func,
        name=name,
        description=description,
        parameter_descriptions=parameter_descriptions,
        requires_corpus=False,
    )


def create_typed_pydantic_ai_tool(func: Callable) -> Callable:
    """Create a fully typed Pydantic AI callable tool using function type hints.

    Args:
        func: Python function with proper type annotations

    Returns:
        PydanticAI-compatible callable function with enhanced type information
    """
    return PydanticAIToolFactory.create_typed_tool_from_function(func)

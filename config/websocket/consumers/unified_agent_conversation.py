"""
UnifiedAgentConsumer

A single WebSocket consumer that handles all agent conversation contexts:
- Corpus-level queries (replaces CorpusQueryConsumer)
- Document queries with corpus context (replaces DocumentQueryConsumer)
- Standalone document queries (replaces StandaloneDocumentQueryConsumer)

This DRY refactoring reduces ~1500 lines of duplicated code into a single,
maintainable consumer that supports dynamic agent selection.

Query Parameters:
    corpus_id: Optional GraphQL ID for corpus context
    document_id: Optional GraphQL ID for document context
    conversation_id: Optional GraphQL ID for existing conversation
    agent_id: Optional GraphQL ID for specific agent (uses default if omitted)

Agent Selection Logic:
    1. If agent_id provided → use that specific agent configuration
    2. If document_id provided → use default-document-agent (GLOBAL)
    3. If corpus_id provided → use default-corpus-agent (GLOBAL)
    4. Otherwise → reject connection (no context)
"""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.parse
import uuid
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from functools import partial
from typing import Any, cast

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.conf import settings
from django.db.models import QuerySet

from config.ratelimit.decorators import check_ws_rate_limit
from config.websocket.auth_handshake import AuthHandshakeMixin
from config.websocket.database_threads import run_on_database_thread
from config.websocket.middleware import (
    WS_CLOSE_PERMISSION_DENIED,
    WS_CLOSE_RATE_LIMITED,
    WS_CLOSE_UNAUTHENTICATED,
)
from config.websocket.utils.auth_helpers import check_auth_and_close_if_failed
from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.constants.context_guardrails import WS_ERROR_CONTEXT_EXHAUSTED
from opencontractserver.constants.conversations import (
    REQUEST_CLOSED_TEXT,
    REQUEST_DECIDED_TEXT,
    WS_ERROR_REQUEST_CLOSED,
)
from opencontractserver.constants.websocket import (
    AGENT_MAX_PENDING_TURNS,
    AGENT_TURN_DISCONNECT_GRACE_SECONDS,
)
from opencontractserver.conversations.models import ChatMessage, MessageType
from opencontractserver.conversations.services import ConversationService
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.llms import agents
from opencontractserver.llms.agents.core_agents import (
    ApprovalNeededEvent,
    ApprovalResultEvent,
    ContentEvent,
    CoreAgent,
    CoreConversationManager,
    ErrorEvent,
    FinalEvent,
    MessageState,
    ResumeEvent,
    SourceEvent,
    ThoughtEvent,
)
from opencontractserver.llms.agents.mention_extractor import (
    ExtractedMention,
    extract_agent_mentions,
)
from opencontractserver.llms.exceptions import RequestClosed
from opencontractserver.llms.tools.delegation_tools import (
    StreamRelay,
    build_delegation_tool,
    filter_by_scope,
)
from opencontractserver.llms.types import AgentFramework
from opencontractserver.shared.openings import Openings
from opencontractserver.shared.refusals import hand_over, stored_afterwards
from opencontractserver.shared.request_memo import deciding
from opencontractserver.shared.services.base import BaseService
from opencontractserver.utils.ids import primary_key

logger = logging.getLogger(__name__)

# The query parameters that hold an ID.
ID_PARAMS = (
    "corpus_id",
    "document_id",
    "agent_id",
    "conversation_id",
    "load_from_conversation_id",
)


class UnifiedAgentConsumer(AuthHandshakeMixin, AsyncWebsocketConsumer):
    """
    Unified WebSocket consumer for all agent conversation contexts.

    Supports corpus queries, document queries (with or without corpus),
    and dynamic agent selection via query parameters.
    """

    # Instance state
    agent = None
    agent_config: AgentConfiguration | None = None
    corpus: Corpus | None = None
    document: Document | None = None
    session_id: str | None = None
    user_id: int | None = None

    # IDs extracted from query params
    corpus_id: int | None = None
    document_id: int | None = None
    agent_config_id: int | None = None
    conversation_id: int | None = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.consumer_id = uuid.uuid4()
        self._is_connected = False
        # Parallel tool calls share the conductor's message ID. The client
        # displays one approval at a time and echoes only that ID, so keep
        # the lock until the displayed request has received its decision.
        self._approval_lock = asyncio.Lock()
        self._pending_approvals: dict[tuple[int, int], asyncio.Future] = {}
        # The prompt of a delegate that is open, and those that were answered. All of
        # one turn are shown with the same message, so that does not tell them apart.
        self._open_prompt: str | None = None
        self._answered_prompts: set[str | None] = set()
        # The ``delegate_to_<slug>`` tools that the agent was built with, for the
        # turn that mentioned those agents. The next question gets an agent
        # without them, so that they don't leak into a turn the user didn't
        # intend them for.
        self._delegation_tools: list[Any] = []
        # What the agent was built for; see ``_agent_basis``.
        self._built_for: tuple[int | None, bool] = (None, False)
        # Frames being handled in the background; see ``websocket_receive``.
        self._frame_tasks: set[asyncio.Task] = set()
        # Turns share ``self.agent`` and the conversation, so only one runs at
        # a time. Waiters acquire the lock in the order their frames arrived.
        self._turn_lock = asyncio.Lock()
        self._client_disconnected = False
        logger.debug(f"[UnifiedAgent {self.consumer_id}] __init__ called.")

    # -------------------------------------------------------------------------
    #  WebSocket lifecycle
    # -------------------------------------------------------------------------

    async def __call__(self, scope, receive, send) -> None:
        """Run the consumer; no frame task may outlive it."""
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._stop_frame_tasks()

    async def _stop_frame_tasks(self, grace_seconds: float = 0) -> None:
        """Cancel background frames, first giving them time to finish."""
        if grace_seconds and self._frame_tasks:
            await asyncio.wait(self._frame_tasks, timeout=grace_seconds)
        tasks = list(self._frame_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def connect(self) -> None:
        """
        Authenticate, extract context from query params, validate permissions,
        resolve agent configuration, and accept the connection.
        """
        self.session_id = str(uuid.uuid4())
        logger.debug(
            f"[UnifiedAgent {self.consumer_id} | Session {self.session_id}] "
            f"connect() called. Path: {self.scope['path']}"
        )

        try:
            # 0. Rate limit new connections (skip JSON message — connection
            #    is about to be closed so the client won't see it)
            if await check_ws_rate_limit(self, "WS_CONNECT", send_message=False):
                await self.close(code=WS_CLOSE_RATE_LIMITED)
                return

            # 1. Parse query parameters
            if not await self._parse_query_params():
                await self.close(code=WS_CLOSE_PERMISSION_DENIED)
                return

            # 2. Validate we have at least some context
            if not self.corpus_id and not self.document_id:
                err_msg = (
                    "No context provided. Must specify corpus_id or document_id "
                    "in query parameters."
                )
                logger.error(f"[Session {self.session_id}] {err_msg}")
                await self.close(code=WS_CLOSE_UNAUTHENTICATED)
                return

            # 3. Check authentication
            # allow_anonymous=True since we allow access to public documents/corpora
            if await check_auth_and_close_if_failed(
                self, self.session_id, allow_anonymous=True
            ):
                return

            user = self.current_user
            is_authenticated = user and user.is_authenticated

            if is_authenticated:
                self.user_id = user.id

            # 4. Load the corpus and document, if any. One that is missing closes
            # the socket like one the user may not read.
            if not await self._load_resources(
                user
            ) or not await self._validate_resource_permissions(user):
                logger.warning(
                    f"[Session {self.session_id}] Permission denied for user "
                    f"{getattr(user, 'id', 'anonymous')} on requested resources."
                )
                await self.close(code=4003)
                return

            # 5. Resolve agent configuration
            self.agent_config = await self._resolve_agent_config()
            if not self.agent_config:
                logger.error(
                    f"[Session {self.session_id}] Could not resolve agent configuration"
                )
                await self.close(code=4004)
                return

            logger.debug(
                f"[Session {self.session_id}] Using agent: {self.agent_config.name} "
                f"(slug={self.agent_config.slug})"
            )

            # 6. Accept connection (echoes subprotocol + sends initial AUTH_OK)
            await self.accept_with_auth()
            self._is_connected = True
            logger.debug(f"[Session {self.session_id}] Connection accepted.")

        except Exception as e:
            logger.error(
                f"[Session {self.session_id}] Error during connection: {e}",
                exc_info=True,
            )
            await self.close(code=WS_CLOSE_UNAUTHENTICATED)

    async def disconnect(self, close_code: int) -> None:
        """Clean up on socket close.

        Cancels any in-flight sub-agent approval futures BEFORE clearing the
        agent reference so awaiting delegation tool bodies unwind cleanly
        instead of leaking asyncio tasks and leaving ``AWAITING_APPROVAL``
        rows pinned forever.  ``on_approval``'s ``CancelledError`` handler
        already pops each entry, so cancellation propagates without leaks.

        A turn that is still running gets a short grace period to finish and
        save its answer, unless the socket closed because access was revoked.
        The authorization watchdog stays on until then.
        """
        logger.debug(
            f"[UnifiedAgent {self.consumer_id} | Session {self.session_id}] "
            f"disconnect() called. Code={close_code}"
        )
        self._client_disconnected = True
        for future in list(self._pending_approvals.values()):
            if not future.done():
                future.cancel()
        await self._stop_frame_tasks(
            AGENT_TURN_DISCONNECT_GRACE_SECONDS if self._handshake_connected else 0
        )
        await self.cleanup_auth_handshake()
        self._is_connected = False
        self.agent = None

    # -------------------------------------------------------------------------
    #  Resource permission validation (AuthHandshakeMixin override)
    # -------------------------------------------------------------------------

    async def _load_resources(self, user) -> bool:
        """Load the corpus and document the client asked for, if it may read them."""
        load = database_sync_to_async(BaseService.get_or_none)
        if self.corpus_id:
            self.corpus = await load(Corpus, self.corpus_id, user)
            if self.corpus is None:
                return False
        if self.document_id:
            self.document = await load(Document, self.document_id, user)
            if self.document is None:
                return False
        return True

    async def _validate_resource_permissions(self, user) -> bool:
        """
        Whether the user may still read what this consumer is bound to, and still
        use the agent that the client asked for.

        AuthHandshakeMixin asks for every client frame and periodically, so
        all checks share one trip to a database thread.
        """
        from opencontractserver.conversations.models import Conversation

        bound = [
            (model, pk)
            for model, pk in (
                (Corpus, self.corpus.pk if self.corpus is not None else None),
                (Document, self.document.pk if self.document is not None else None),
                (Conversation, self.conversation_id),
            )
            if pk is not None
        ]
        # A default agent is picked again instead (``_has_agent_config``).
        asked_for_agent = self.agent_config_id and self.agent_config is not None

        def all_usable() -> bool:
            with deciding():
                return all(BaseService.is_readable(*row, user) for row in bound) and (
                    not asked_for_agent or self._find_asked_for_agent(user) is not None
                )

        return await database_sync_to_async(all_usable)()

    # -------------------------------------------------------------------------
    #  Query param parsing
    # -------------------------------------------------------------------------

    async def _parse_query_params(self) -> bool:
        """Read the IDs in the query string, and say whether all of them are IDs.

        One that cannot be read must not count as missing. The session would cover
        something else than the client asked for.
        """
        query_string = self.scope.get("query_string", b"").decode("utf-8")
        params = urllib.parse.parse_qs(query_string)

        ids = {
            name: primary_key(params[name][0]) for name in ID_PARAMS if name in params
        }
        self.corpus_id = ids.get("corpus_id")
        self.document_id = ids.get("document_id")
        self.agent_config_id = ids.get("agent_id")
        self.conversation_id = ids.get("conversation_id") or ids.get(
            "load_from_conversation_id"
        )

        logger.debug(
            f"[Session {self.session_id}] Parsed params: "
            f"corpus_id={self.corpus_id}, document_id={self.document_id}, "
            f"agent_id={self.agent_config_id}, conversation_id={self.conversation_id}"
        )
        return None not in ids.values()

    # -------------------------------------------------------------------------
    #  Agent configuration resolution
    # -------------------------------------------------------------------------

    def _usable_agents(self, user) -> QuerySet[AgentConfiguration]:
        """The agents that ``user`` may use in this chat: they can read them, and they
        are switched on, and either global or of the corpus that this is about."""
        agents = BaseService.filter_visible(AgentConfiguration, user)
        return filter_by_scope(
            agents.filter(is_active=True),
            corpus_id=self.corpus_id,
            document_id=self.document_id,
        )

    def _find_asked_for_agent(self, user) -> AgentConfiguration | None:
        """The agent of the ``agent_id`` in the query string."""
        return BaseService.find(self._usable_agents(user), self.agent_config_id, user)

    async def _resolve_agent_config(self) -> AgentConfiguration | None:
        """
        Resolve which agent configuration to use.

        Priority:
        1. Explicit agent_id → use that agent, if the user may use it here
        2. document_id present → default-document-agent
        3. corpus_id present → ``Corpus.default_agent``, else default-corpus-agent

        The explicit-agent path starts from ``_usable_agents``, like a mention
        does. The default agents are GLOBAL/active so the guard isn't load-bearing
        for paths 2/3.

        ``Corpus.default_agent`` is consulted before the global slug so a
        corpus can carry its own default without every caller having to pass
        ``agent_id``. It is a deliberate FK rather than a query over
        CORPUS-scoped agents: corpora hold scoped agents for unrelated
        purposes, and picking positionally among them would silently hand
        chat to whichever sorted first. ``Corpus.save`` guarantees the target
        is GLOBAL or scoped to this same corpus, so no cross-corpus leak is
        reachable through this path.
        """
        # Priority 1: Explicit agent_id
        if self.agent_config_id:
            agent_config = await database_sync_to_async(self._find_asked_for_agent)(
                self.current_user
            )
            if agent_config is None:
                logger.error(
                    f"[Session {self.session_id}] "
                    f"Specified agent cannot be used here: {self.agent_config_id}"
                )
                return None
            return agent_config

        # Priority 2: Document context → default document agent
        if self.document_id:
            try:
                return await AgentConfiguration.objects.aget(
                    slug="default-document-agent", is_active=True
                )
            except AgentConfiguration.DoesNotExist:
                logger.error(
                    f"[Session {self.session_id}] "
                    "Default document agent not found (slug=default-document-agent)"
                )
                return None

        # Priority 3: Corpus context → the corpus's own default, else global
        if self.corpus_id:
            corpus_default = await self._corpus_default_agent()
            if corpus_default is not None:
                logger.info(
                    f"[Session {self.session_id}] Using corpus default agent "
                    f"{corpus_default.slug!r} for corpus {self.corpus_id}"
                )
                return corpus_default
            try:
                return await AgentConfiguration.objects.aget(
                    slug="default-corpus-agent", is_active=True
                )
            except AgentConfiguration.DoesNotExist:
                logger.error(
                    f"[Session {self.session_id}] "
                    "Default corpus agent not found (slug=default-corpus-agent)"
                )
                return None

        # Neither a document nor a corpus in scope: nothing to resolve.
        return None

    async def _corpus_default_agent(self) -> AgentConfiguration | None:
        """``Corpus.default_agent`` for this session's corpus, if usable.

        One that is switched off, or belongs to another corpus by now, is treated as
        absent rather than as an error: the fallback to the global default keeps corpus
        chat working, which is the behaviour a deactivation is asking for.
        """
        from opencontractserver.corpuses.models import Corpus

        def _lookup() -> AgentConfiguration | None:
            defaults = Corpus.objects.filter(pk=self.corpus_id).values("default_agent")
            return filter_by_scope(
                AgentConfiguration.objects.filter(pk__in=defaults, is_active=True),
                corpus_id=self.corpus_id,
                document_id=self.document_id,
            ).first()

        return await database_sync_to_async(_lookup)()

    # -------------------------------------------------------------------------
    #  Message sending
    # -------------------------------------------------------------------------

    async def send_standard_message(
        self,
        msg_type: MessageType,
        content: str = "",
        data: dict[str, Any] | None = None,
    ) -> None:
        """Send a standardized JSON message over the WebSocket."""
        if data is None:
            data = {}

        await self.send(
            json.dumps({"type": msg_type, "content": content, "data": data})
        )

    async def _send_safe(
        self,
        msg_type: MessageType,
        content: str = "",
        data: dict[str, Any] | None = None,
    ) -> bool:
        """
        Send a message, returning False (instead of raising) when the
        socket is already closed.  This prevents cascading exceptions
        through PydanticAI's async generators during mid-stream disconnects.
        """
        if not self._is_connected:
            return False
        try:
            await self.send_standard_message(msg_type, content, data)
            return True
        except Exception:
            self._is_connected = False
            logger.debug(
                f"[Session {self.session_id}] Send failed (client disconnected)."
            )
            return False

    # -------------------------------------------------------------------------
    #  Main message handler
    # -------------------------------------------------------------------------

    async def websocket_receive(self, message: dict[str, Any]) -> None:
        """Admit frames in order, leaving slow turns to background tasks."""
        await self.receive(message.get("text") or "", background=True)

    async def _submit_turn(
        self, turn: Callable[[], Awaitable[None]], *, background: bool
    ) -> None:
        """Bound queued questions and conductor resumes on this socket."""
        if not background:
            await self._run_turn(turn)
            return
        if len(self._frame_tasks) >= 1 + AGENT_MAX_PENDING_TURNS:
            await self.send(
                text_data=json.dumps(
                    {
                        "type": "RATE_LIMITED",
                        "error": "Too many queued questions. Wait for an answer before retrying.",
                        "retry_after": 1,
                    }
                )
            )
            return
        task = asyncio.create_task(self._run_in_background(turn, hand_over()))
        self._frame_tasks.add(task)
        task.add_done_callback(self._frame_finished)

    def _frame_finished(self, task: asyncio.Task) -> None:
        self._frame_tasks.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error(
                "[Session %s] Unhandled error in a WebSocket frame",
                self.session_id,
                exc_info=error,
            )

    async def receive(self, text_data: str, *, background: bool = False) -> None:
        """
        Handle incoming WebSocket messages.

        Expected payloads:
        - Auth refresh: {"type": "AUTH", "token": "..."}
        - Query: {"query": "user question"}
        - Approval: {"approval_decision": true/false, "llm_message_id": 123}
        """
        logger.debug("[Session %s] Received WebSocket frame", self.session_id)

        try:
            payload: dict[str, Any] = json.loads(text_data)
        except json.JSONDecodeError:
            await self._send_safe(
                msg_type="SYNC_CONTENT",
                data={"error": "Malformed JSON payload."},
            )
            return

        # Route AUTH refresh frames before anything else (per-connection
        # cooldown + DB-backed token validation live in handle_auth_message).
        if isinstance(payload, dict) and payload.get("type") == "AUTH":
            await self.handle_auth_message(payload)
            return

        try:
            # Handle approval workflow
            if "approval_decision" in payload:
                if await check_ws_rate_limit(
                    self, "WRITE_LIGHT", group_suffix="approval"
                ):
                    return
                await self._handle_approval_decision(payload, background=background)
                return

            if await check_ws_rate_limit(self, "AI_QUERY", group_suffix="agent_query"):
                return
            await self._submit_turn(
                partial(self._answer_query, payload), background=background
            )
        except Exception as e:
            await self._report_frame_error(e)

    async def _report_frame_error(self, error: Exception) -> None:
        logger.exception(
            "[Session %s] Error during message processing", self.session_id
        )
        await self._send_safe(
            msg_type="SYNC_CONTENT",
            data={"error": f"Error during message processing: {error}"},
        )

    async def _run_in_background(
        self, turn: Callable[[], Awaitable[None]], opened: Openings
    ) -> None:
        """A turn can outlive its message, and what ``dispatch`` stores of it. ``opened`` is
        what the message has opened before."""
        async with stored_afterwards(opened):
            await self._run_turn(turn)

    async def _run_turn(self, turn: Callable[[], Awaitable[None]]) -> None:
        """Run an agent turn once every turn requested before it has ended."""
        behind_other_frames = len(self._frame_tasks) > 1
        async with self._turn_lock:
            if self._client_disconnected or not self._is_connected:
                return
            # ``dispatch`` authorized this frame when it arrived, which may be
            # minutes ago if it had to wait.
            if behind_other_frames and not await self.ensure_authorized():
                return
            try:
                if not await self._may_write():
                    await self._send_safe(
                        msg_type="SYNC_CONTENT",
                        data={"error": ConversationService.LOCKED},
                    )
                elif not await self._has_agent_config():
                    await self._send_safe(
                        msg_type="SYNC_CONTENT",
                        data={"error": "No agent is available for this chat."},
                    )
                else:
                    await turn()
            except Exception as e:
                await self._report_frame_error(e)

    async def _may_write(self) -> bool:
        """Whether the user can still write in the conversation of this socket.

        The agent is kept between turns, and a thread can be locked meanwhile.
        Without an account or a conversation, nothing is saved in one.
        """
        if not self.user_id or not self.conversation_id:
            return True
        return await database_sync_to_async(ConversationService.can_post)(
            self.scope["user"], self.conversation_id
        )

    async def _may_have_personal_memory(self) -> bool:
        """Whether nobody but the user reads what the agent says in this chat."""
        if self.user_id is None:
            return False
        return await database_sync_to_async(ConversationService.is_private_chat_of)(
            self.conversation_id, self.user_id
        )

    async def _has_agent_config(self) -> bool:
        """Whether there is an agent to use. A default one can be switched off during
        the chat, and then the next in line answers."""
        default = None if self.agent_config_id else self.agent_config
        if default is None:
            return True
        user = self.current_user

        def still_usable() -> bool:
            return self._usable_agents(user).filter(pk=default.pk).exists()

        if await database_sync_to_async(still_usable)():
            return True
        config = await self._resolve_agent_config()
        if config is None:
            return False
        self.agent_config = config
        return True

    async def _agent_basis(self) -> tuple[int | None, bool]:
        """What an agent for this chat is built for: its configuration, and whether it
        may have the personal memory of its user, which sharing the chat decides."""
        config_id = getattr(self.agent_config, "pk", None)
        return config_id, await self._may_have_personal_memory()

    async def _agent_fits(self) -> bool:
        """Whether the agent, which is kept between turns, can go on with this one.

        One whose replacement could not be built does not, until that succeeds.
        """
        return self._built_for == await self._agent_basis()

    async def _answer_query(self, payload: dict[str, Any]) -> None:
        """Answer one user query, rebuilding the agent when the turn needs it."""

        # Handle user query
        user_query: str = payload.get("query", "").strip()
        if not user_query:
            logger.warning(f"[Session {self.session_id}] Empty query received.")
            await self._send_safe(
                msg_type="SYNC_CONTENT",
                content="No query provided.",
            )
            return

        logger.debug(
            f"[Session {self.session_id}] Received query: '{user_query[:100]}...'"
        )

        # Resolve @-mentioned delegation targets BEFORE we touch the
        # agent so the conductor can be rebuilt with the right tool set
        # for this turn.  Silent fallback: invisible / out-of-scope
        # mentions are dropped without surfacing to the user.
        mentions = extract_agent_mentions(user_query)
        delegation_targets: list[AgentConfiguration] = (
            await self._resolve_delegation_targets(mentions) if mentions else []
        )

        # Track whether the conductor is being created fresh on this turn
        # for downstream title-generation gating.
        is_new_conversation = self.agent is None and not self.conversation_id

        # Per-turn conductor (re)build whenever delegation tools are
        # needed.  Even if the agent was created on a previous turn
        # without delegation tools, we rebuild here so the conductor
        # gets fresh ``delegate_to_<slug>`` tools wired in.  Conversation
        # state is preserved because we pass ``conversation_id=``
        # through ``_initialize_agent`` (cached after first build).
        relay_factory: Any = None
        parent_message_id_box: dict[str, int | None] | None = None
        if delegation_targets:
            # Allocate the shared one-slot ``parent_message_id`` box and
            # pass it through the factory AND into ``_stream_agent_response``;
            # the stream helper latches the conductor's message id into it
            # on the first streamed event so sub-agent relay closures see
            # the right ``parent_message_id`` for attribution.
            parent_message_id_box = self._make_parent_message_id_box()
            relay_factory = self._build_stream_relay_factory(
                parent_message_id_box=parent_message_id_box,
            )
            # Build the delegation tools.  Sub-agents do not share history
            # with the conductor per the spec; the body builds an
            # ephemeral sub-agent on invocation.
            delegation_tools = [
                build_delegation_tool(
                    agent,
                    relay_factory=relay_factory,
                    user=self.scope.get("user"),
                    corpus=self.corpus,
                    document=self.document,
                )
                for agent in delegation_targets
            ]
            # Snake-case normalization of slugs (``my-agent`` and
            # ``my_agent`` both → ``delegate_to_my_agent``) means two
            # in-scope agents could in principle produce the same tool
            # name.  ``AgentConfiguration.slug`` is ``SlugField(unique=True)``
            # and ``save()`` normalizes to ``-`` so the normal path can't
            # produce a collision, but admin/fixture/management-command
            # writes that bypass ``save()`` can.  Dedup defensively here so
            # the conductor never sees two ``CoreTool`` instances with
            # identical names (which would silently shadow each other in
            # pydantic-ai's tool registry).  Keep the first; warn loud on
            # the rest so the underlying data issue is visible.
            seen_tool_names: dict[str, Any] = {}
            for tool in delegation_tools:
                if tool.name in seen_tool_names:
                    logger.warning(
                        "[delegate] Duplicate delegation tool name %r — "
                        "dropping later instance. This indicates two "
                        "AgentConfiguration slugs collide after "
                        "snake-case normalization (e.g. 'my-agent' and "
                        "'my_agent'); fix the slug in the DB.",
                        tool.name,
                    )
                    continue
                seen_tool_names[tool.name] = tool
            delegation_tools = list(seen_tool_names.values())
            # Recreate the conductor with the augmented tool list.  The
            # cached ``self.conversation_id`` (set in ``_initialize_agent``)
            # threads the existing chat state through so we don't fork a
            # new conversation per turn.
            await self._initialize_agent(extra_tools=delegation_tools)
        elif (
            self.agent is None or self._delegation_tools or not await self._agent_fits()
        ):
            # Rebuild clean if (a) we have no agent yet, (b) the previous turn
            # attached ``delegate_to_<slug>`` tools, or (c) the chat changed.
            # Without this, stale delegation tools would remain wired to
            # the conductor across turns the user did NOT intend them for,
            # letting the LLM silently invoke a previously-mentioned agent.
            await self._initialize_agent()

        # Check for context exhaustion (anonymous ephemeral sessions only)
        if (
            self.user_id is None
            and self.agent
            and (
                conversation_manager := getattr(
                    self.agent, "conversation_manager", None
                )
            )
            is not None
            and conversation_manager.context_exhausted
        ):
            await self._send_safe(
                msg_type="ASYNC_ERROR",
                content="This conversation has reached its context limit. "
                "Please start a new chat to continue.",
                data={
                    "error_type": WS_ERROR_CONTEXT_EXHAUSTED,
                },
            )
            return

        # Generate title for new conversations (authenticated users only) in background
        if is_new_conversation and self.user_id:
            # On its own database thread, because it may outlive this socket.
            asyncio.create_task(
                run_on_database_thread(self._async_set_conversation_title(user_query))
            )

        # Stream the response.  When delegation is active for this turn,
        # ``parent_message_id_box`` is the shared one-slot box the stream
        # helper latches the conductor's first ``llm_message_id`` into so
        # sub-agent relay closures see the right ``parent_message_id`` for
        # attribution. ``None`` otherwise — the helper is no-op for the box.
        await self._stream_agent_response(
            user_query, parent_message_id_box=parent_message_id_box
        )

    # -------------------------------------------------------------------------
    #  Agent initialization
    # -------------------------------------------------------------------------

    async def _initialize_agent(
        self,
        *,
        extra_tools: list[Any] | None = None,
    ) -> None:
        """Create the agent instance based on context and agent configuration.

        Args:
            extra_tools: Per-turn tools to append to the conductor's tool
                list (used for ``delegate_to_<slug>`` injection).  The base
                agent factory still resolves its standard tool set; these are
                appended on top — after any tool-identifier strings from an
                explicitly-selected agent config's ``available_tools``
                (``api._resolve_tools`` accepts ``CoreTool`` instances,
                callables, and registry name strings alike).

        Note:
            ``PydanticAIDocumentAgent.create`` / ``PydanticAICorpusAgent.create``
            build the registry-derived "auto" tools (vector search,
            note retrieval, custom budget-aware tools, etc.) into the agent's
            ``effective_tools`` and then merge any caller-supplied ``tools``
            via ``deduplicate_tools(effective_tools, tools, context="Caller")``.
            That is — passing ``extra_tools=[...]`` here MERGES with the
            default tool set, it does NOT replace it.  Document and corpus
            retrieval tools remain available on delegation turns.
        """
        logger.debug(f"[Session {self.session_id}] Initializing agent...")

        # Build kwargs for agent factory
        basis = await self._agent_basis()
        _, personal_memory = basis
        previous = getattr(self.agent, "conversation_manager", None)
        agent_kwargs: dict[str, Any] = {
            "user_id": self.user_id,
            "personal_memory": personal_memory,
        }

        if self.conversation_id:
            agent_kwargs["conversation_id"] = self.conversation_id

        # Explicitly-selected agents (``?agent_id=...``) get their configured
        # persona and tool list threaded into the factory, matching the
        # delegation sub-agent path (``build_delegation_tool``) and the
        # Celery corpus-action path (``_resolve_action_tools``).
        #
        # Agents resolved by FALLBACK (no ``agent_id`` given) were historically
        # excluded outright, because a generic default's ``system_instructions``
        # would REPLACE — and so clobber — the richer per-corpus persona. That
        # reasoning is specific to REPLACE, which was the only mode when the
        # guard was written. An EXTEND config appends to the context-derived
        # prompt instead of consuming it, so the clobber it guards against
        # cannot occur; excluding EXTEND configs here only means a corpus
        # default is resolved and then silently ignored, which is the harder
        # failure to diagnose. REPLACE keeps the original behaviour on the
        # fallback path.
        #
        # ``getattr`` with a default rather than a direct attribute read: the
        # field is non-null on the model, but this attribute is also reached on
        # objects that only stand in for one, and REPLACE is the documented
        # default — so "absent" and "REPLACE" must behave identically. A direct
        # read turns a partially-populated config into an AttributeError on a
        # path that previously never touched the field at all.
        config_tools: list[Any] = []
        if self.agent_config and (
            self.agent_config_id
            or getattr(self.agent_config, "system_instructions_mode", None) == "EXTEND"
        ):
            if self.agent_config.system_instructions:
                # ``system_instructions_mode`` decides whether these instructions
                # REPLACE the context-derived persona (the historical default)
                # or EXTEND it.
                #
                # EXTEND exists because the two behaviours here were asymmetric:
                # instructions replaced while tools merged, so attaching a tool
                # to a corpus agent cost you the persona that knows the corpus.
                # The only workaround was to paste the whole persona into
                # ``system_instructions``, duplicating it into a second row that
                # drifts from the corpus silently.
                #
                # EXTEND rides ``extra_system_context``, which the factory drains
                # through ``AgentConfig.resolve_system_prompt`` AFTER resolving
                # the persona — the mechanism added for issue #2247 for exactly
                # this "append without consuming the persona signal" case.
                # Setting ``system_prompt`` here instead would consume the
                # "caller supplied nothing" signal and discard the persona, which
                # is the bug #2247 was.
                if self.agent_config.system_instructions_mode == "EXTEND":
                    agent_kwargs["extra_system_context"] = (
                        self.agent_config.system_instructions
                    )
                else:
                    agent_kwargs["system_prompt"] = (
                        self.agent_config.system_instructions
                    )
            # Tool identifier strings resolve via ``ToolFunctionRegistry`` in
            # ``api._resolve_tools`` and MERGE with the factory's default
            # tool set (see the Note in this method's docstring).
            config_tools = list(self.agent_config.available_tools or [])

        # Thread the per-agent LLM override (``AgentConfiguration.preferred_llm``)
        # into the factory so interactive chat honors it. Without this the
        # interactive WebSocket path silently falls back to the corpus/install
        # default model, diverging from the Celery (agent_tasks.py) and
        # delegation (delegation_tools.py) paths, which both pass
        # ``agent_preferred_llm=``. The factory treats this as the top-of-chain
        # override that wins over ``Corpus.preferred_llm`` and the install
        # default (see api.for_document/for_corpus and agent_factory).
        if self.agent_config and self.agent_config.preferred_llm:
            agent_kwargs["agent_preferred_llm"] = self.agent_config.preferred_llm

        # Unlike the instructions and tools, this takes nothing away from the persona of
        # a default agent, so it counts for those as well.
        marked = getattr(self.agent_config, "permission_required_tools", None)
        if marked:
            agent_kwargs["ask_first_tools"] = marked

        if config_tools or extra_tools:
            agent_kwargs["tools"] = [*config_tools, *(extra_tools or [])]

        # Choose factory method based on context
        framework = AgentFramework(settings.LLMS_DEFAULT_AGENT_FRAMEWORK)
        if self.document:
            # Document-level agent (with or without corpus)
            agent_kwargs["document"] = self.document
            agent_kwargs["corpus"] = self.corpus  # May be None for standalone

            # For standalone documents, pick embedder from existing embeddings
            if not self.corpus:
                embedder_path = await self._pick_document_embedder()
                if embedder_path:
                    agent_kwargs["embedder"] = embedder_path

            self.agent = await agents.for_document(**agent_kwargs, framework=framework)
        elif self.corpus:
            # Corpus-level agent
            agent_kwargs["corpus"] = self.corpus_id

            if (
                hasattr(self.corpus, "preferred_embedder")
                and self.corpus.preferred_embedder
            ):
                agent_kwargs["embedder"] = self.corpus.preferred_embedder

            self.agent = await agents.for_corpus(**agent_kwargs, framework=framework)
        else:
            raise ValueError("No valid context for agent initialization")

        self._delegation_tools = list(extra_tools or [])
        self._built_for = basis
        manager = getattr(self.agent, "conversation_manager", None)
        if isinstance(manager, CoreConversationManager) and isinstance(
            previous, CoreConversationManager
        ):
            manager.take_over(previous)

        # A rejected resume can create a replacement conversation. Pinned
        # replies and subsequent rebuilds must follow the manager's actual
        # choice, including None for a session without persistence.
        self.conversation_id = self.agent.get_conversation_id()

        logger.debug(
            f"[Session {self.session_id}] Agent initialized. "
            f"Conversation ID: {self.conversation_id}"
        )

    async def _pick_document_embedder(self) -> str | None:
        """
        For standalone documents, choose an embedder that already exists
        on the document's structural annotations.
        """
        if not self.document:
            return None

        from opencontractserver.annotations.models import Embedding

        document_id = self.document.id

        def get_embedder_paths():
            return list(
                Embedding.objects.filter(
                    annotation__document_id=document_id,
                    annotation__structural=True,
                )
                .values_list("embedder_path", flat=True)
                .distinct()
            )

        paths = await database_sync_to_async(get_embedder_paths)()

        if paths:
            logger.debug(
                f"[Session {self.session_id}] Using existing embedder: {paths[0]}"
            )
            return paths[0]
        else:
            from opencontractserver.pipeline.utils import get_default_embedder_path

            logger.debug(
                f"[Session {self.session_id}] No existing embedder found, using default"
            )
            return await database_sync_to_async(get_default_embedder_path)()

    # -------------------------------------------------------------------------
    #  Conversation title generation
    # -------------------------------------------------------------------------

    async def _generate_conversation_title(self, user_query: str) -> str:
        """
        Generate a concise conversation title based on the initial user query.

        Routes through the LLM registry (per-corpus ``preferred_llm`` →
        install-wide ``PipelineSettings.default_llm`` → Django settings) via
        :func:`~opencontractserver.llms.completions.agenerate_text` rather than a
        hardcoded model, so titles honour the configured LLM. Title generation
        is incidental infra — not a deliberate model override — so it must
        consume the same default the rest of the corpus uses.
        """
        try:
            from opencontractserver.llms.completions import agenerate_text

            instructions = (
                "You are a helpful assistant that creates very concise chat titles. "
                "Create a brief (maximum 5 words) title that captures the essence "
                "of what the user is asking about."
            )

            prompt = (
                f"Create a brief title for a conversation starting with this query: "
                f"{user_query}"
            )

            # Defer to the corpus's preferred LLM when present; otherwise the
            # helper falls back to the install-wide default / Django settings.
            # ``self.corpus`` may be unset (document-only sessions / early calls),
            # so resolve defensively.
            corpus = getattr(self, "corpus", None)
            corpus_preferred = getattr(corpus, "preferred_llm", None)

            from opencontractserver.constants.llm import (
                TITLE_GENERATION_TEMPERATURE,
            )

            title = await agenerate_text(
                prompt,
                instructions=instructions,
                corpus_preferred=corpus_preferred,
                temperature=TITLE_GENERATION_TEMPERATURE,
            )
            return title or f"Conversation {uuid.uuid4()}"
        except Exception as e:
            logger.error(
                f"[Session {self.session_id}] Error generating conversation title: {e}"
            )
            return f"Conversation {uuid.uuid4()}"

    async def _async_set_conversation_title(self, user_query: str) -> None:
        """
        Generate and persist a title for the current conversation without
        blocking the stream.
        """
        try:
            if self.agent is None:
                return

            convo_id = self.agent.get_conversation_id()
            if convo_id:
                from opencontractserver.conversations.models import Conversation

                conversation = await Conversation.objects.aget(id=convo_id)
                if conversation and not getattr(conversation, "title", None):
                    title = await self._generate_conversation_title(user_query)
                    conversation.title = title
                    await conversation.asave(update_fields=["title"])
        except Exception as e:
            logger.error(
                f"[Session {self.session_id}] Async title generation failed: {e}",
                exc_info=True,
            )

    # -------------------------------------------------------------------------
    #  Delegation: scope resolution + StreamRelay factory
    # -------------------------------------------------------------------------

    async def _resolve_delegation_targets(
        self, mentions: list[ExtractedMention]
    ) -> list[AgentConfiguration]:
        """Filter mentions to the agents visible AND in-scope for this chat.

        Silently drops any mention whose target is invisible to the current
        user or out-of-scope for the chat (corpus-scoped agent referenced
        from a different corpus, etc.).  Returns the AgentConfiguration
        rows in the order their slugs appear in ``mentions``; duplicates
        are removed.
        """
        slugs = [m.slug for m in mentions if m.slug]
        if not slugs:
            return []

        user = self.current_user

        def _lookup() -> list[AgentConfiguration]:
            usable = self._usable_agents(user).filter(slug__in=slugs)
            by_slug = {a.slug: a for a in usable}
            ordered: list[AgentConfiguration] = []
            seen: set[str] = set()
            for slug in slugs:
                if slug in by_slug and slug not in seen:
                    seen.add(slug)
                    ordered.append(by_slug[slug])
            return ordered

        return await database_sync_to_async(_lookup)()

    def _make_parent_message_id_box(self) -> dict[str, int | None]:
        """Allocate a one-slot dict used to share the conductor's message id
        with the delegation tool's relay closure once the conductor starts
        streaming.  ``_handle_agent_event`` fills this slot when it sees
        the first event with an ``llm_message_id``.
        """
        return {"value": None}

    def _build_stream_relay_factory(
        self,
        *,
        parent_message_id_box: dict[str, int | None],
    ):
        """Return a callable that produces a ``StreamRelay`` per delegation.

        The relay forwards sub-agent events through ``self._send_safe`` with
        ``data.agent_id`` / ``data.parent_message_id`` /
        ``data.requesting_agent`` enrichment so the frontend can attribute
        sub-agent frames to the right pinned bubble (when ``pin=True``) or
        timeline entry (when ``pin=False``).
        """
        consumer = self

        def _factory(agent: AgentConfiguration, pin: bool) -> StreamRelay:
            # ``slug`` + ``name`` only — the internal DB pk is intentionally not
            # part of the wire chip; consumers attribute by slug.
            agent_chip = {
                "slug": agent.slug,
                "name": agent.name,
            }

            async def on_token(text: str) -> None:
                # Only pinned sub-agents emit ASYNC_CONTENT (their pinned
                # bubble is the visual target).  Timeline-only delegations
                # surface as the conductor's tool_call/tool_result and don't
                # need a separate token stream.
                if not pin or not text:
                    return
                await consumer._send_safe(
                    msg_type="ASYNC_CONTENT",
                    content=text,
                    data={
                        "agent_id": agent.pk,
                        "parent_message_id": parent_message_id_box.get("value"),
                    },
                )

            async def on_thought(thought_text: str, metadata: dict) -> None:
                # Forward sub-agent thoughts only for pinned delegations
                # (so the pinned bubble can show progress); unpinned
                # delegations surface the conductor's own tool call
                # via timeline, so we don't double-emit here.
                if not pin:
                    return
                await consumer._send_safe(
                    msg_type="ASYNC_THOUGHT",
                    content=thought_text or "",
                    data={
                        "agent_id": agent.pk,
                        "parent_message_id": parent_message_id_box.get("value"),
                        **(metadata or {}),
                    },
                )

            async def on_approval(pending_tool_call: dict) -> dict[str, Any]:
                """Bridge sub-agent approval requests through the WebSocket.

                Registers a future keyed by ``(parent_message_id, agent.pk)``
                so ``_handle_approval_decision`` can resolve it when the user
                responds.  Emits ``ASYNC_APPROVAL_NEEDED`` carrying
                ``requesting_agent`` attribution and returns the decision
                payload to the delegation tool body, which then drives
                ``sub_agent.resume_with_approval(...)``.
                """
                parent_id = parent_message_id_box.get("value")
                if parent_id is None:
                    # Should not happen — conductor must have emitted at
                    # least one event before its tool can fire — but guard
                    # against a misuse where the relay is invoked too early.
                    # Tag the decision with ``_error`` so the delegation
                    # body's error guard surfaces this as a proper tool-call
                    # failure (`Sub-agent error: ...`) rather than a silent
                    # empty result that the conductor LLM could
                    # mis-interpret as a successful no-op.
                    logger.warning(
                        "[Session %s] Sub-agent approval requested before "
                        "conductor message id was known; aborting delegation.",
                        consumer.session_id,
                    )
                    return {
                        "approved": False,
                        "llm_message_id": None,
                        "_error": (
                            "Sub-agent approval was requested before the "
                            "conductor emitted its first event; cannot route "
                            "the request to the user."
                        ),
                    }

                async with consumer._approval_lock:
                    # A parallel request may have waited here through disconnect.
                    if consumer._client_disconnected or not consumer._is_connected:
                        raise asyncio.CancelledError
                    future = asyncio.get_running_loop().create_future()
                    key = (parent_id, agent.pk)
                    consumer._pending_approvals[key] = future
                    consumer._open_prompt = uuid.uuid4().hex
                    try:
                        sent = await consumer._send_safe(
                            msg_type="ASYNC_APPROVAL_NEEDED",
                            content="",
                            data={
                                "message_id": parent_id,
                                "approval_id": consumer._open_prompt,
                                "pending_tool_call": pending_tool_call,
                                "tool_name": pending_tool_call.get("name"),
                                "tool_arguments": pending_tool_call.get("arguments"),
                                "requesting_agent": agent_chip,
                            },
                        )
                        if not sent:
                            raise asyncio.CancelledError
                        return await future
                    finally:
                        consumer._pending_approvals.pop(key, None)
                        consumer._open_prompt = None

            async def on_finish(final_text: str) -> int | None:
                """Persist the sub-agent's reply (pinned only) and emit ASYNC_FINISH.

                Single control path keyed off ``pin``:
                  - ``pin=False``: skip persistence AND skip the
                    ASYNC_FINISH frame entirely — the conductor's own
                    tool_call/tool_result pair already captures the
                    delegation in the parent's timeline.
                  - ``pin=True``: emit ASYNC_FINISH so the pinned bubble
                    closes cleanly.  Persistence is attempted only when
                    ``conversation_id`` AND ``user_id`` are set (i.e. an
                    authenticated, conversation-backed turn).  Anonymous
                    ephemeral sessions can't persist a ChatMessage row but
                    the FINISH frame is still useful for the in-memory
                    chat state on the client.
                """
                if not pin:
                    return None

                pinned_message_id: int | None = None
                persistence_failed: bool = False
                if consumer.conversation_id and consumer.user_id is not None:
                    from opencontractserver.conversations.models import (
                        ChatMessage as _ChatMessage,
                    )
                    from opencontractserver.conversations.models import (
                        MessageStateChoices as _MessageStateChoices,
                    )
                    from opencontractserver.conversations.models import (
                        MessageTypeChoices as _MessageTypeChoices,
                    )

                    conversation_id = consumer.conversation_id
                    user_id = consumer.user_id
                    parent_id = parent_message_id_box.get("value")

                    def _persist() -> int | None:
                        message = _ChatMessage.objects.create(
                            conversation_id=conversation_id,
                            msg_type=_MessageTypeChoices.LLM,
                            content=final_text or "",
                            agent_configuration=agent,
                            parent_message_id=parent_id,
                            creator_id=user_id,
                            state=_MessageStateChoices.COMPLETED,
                            data={
                                "pinned": True,
                                "delegated_from": parent_id,
                                "agent_slug": agent.slug,
                            },
                        )
                        return message.id

                    try:
                        pinned_message_id = await database_sync_to_async(_persist)()
                    except Exception:  # pragma: no cover - defensive
                        logger.warning(
                            "[Session %s] Failed to persist pinned sub-agent "
                            "ChatMessage for agent %s",
                            consumer.session_id,
                            agent.slug,
                            exc_info=True,
                        )
                        pinned_message_id = None
                        persistence_failed = True

                # Surface persistence failure as a distinct flag so the UI can
                # warn the user that the pinned bubble exists only in-memory
                # for this session and will not survive a reload. Without
                # this flag the frontend sees a complete-looking response
                # and the discrepancy is only discovered on reload.
                await consumer._send_safe(
                    msg_type="ASYNC_FINISH",
                    content=final_text or "",
                    data={
                        "agent_id": agent.pk,
                        "parent_message_id": parent_message_id_box.get("value"),
                        "pinned_message_id": pinned_message_id,
                        "persistence_failed": persistence_failed,
                        "sources": [],
                        "timeline": [],
                    },
                )

                return pinned_message_id

            return StreamRelay(
                agent=agent,
                pin=pin,
                on_token=on_token,
                on_thought=on_thought,
                on_approval=on_approval,
                on_finish=on_finish,
            )

        return _factory

    # -------------------------------------------------------------------------
    #  Response streaming
    # -------------------------------------------------------------------------

    async def _stream_agent_response(
        self,
        user_query: str,
        *,
        parent_message_id_box: dict[str, int | None] | None = None,
    ) -> None:
        """Stream the agent's response to the client.

        Args:
            user_query: The user's text query.
            parent_message_id_box: Optional one-slot shared box (typically
                produced by ``_make_parent_message_id_box`` and also passed
                into ``_build_stream_relay_factory`` for the same turn).
                When provided, the conductor's first streamed ``llm_message_id``
                is latched into ``box["value"]`` so sub-agent relay closures
                can attribute their frames to this ``parent_message_id``.
                Passing this directly (rather than reading it back off the
                relay factory) keeps the contract explicit and dodges the
                fragile monkey-patch pattern that hid the box on a private
                attribute of the factory callable.
        """
        if self.agent is None:
            logger.error(
                f"[Session {self.session_id}] Agent not initialized for streaming."
            )
            await self._send_safe(
                msg_type="SYNC_CONTENT",
                data={"error": "Agent not initialized."},
            )
            return

        # When OC_LLM_VCR_MODE is set, wrap the LLM HTTP traffic in a vcr.py
        # cassette so the e2e websocket-auth workflow can replay a recorded
        # conversation rather than making real OpenAI/Anthropic calls.
        # In production (env vars unset) the helper is a no-op context manager.
        # Lazy import: vcrpy is a dev/CI dependency and we don't want it
        # touched on the production cold path until this code branch
        # actually runs (which itself is gated on a chat being initiated).
        from opencontractserver.utils.vcr_replay import maybe_vcr_cassette

        try:
            with maybe_vcr_cassette():
                async with aclosing(self.agent.stream(user_query)) as events:
                    async for event in events:
                        if not self._is_connected:
                            logger.debug(
                                f"[Session {self.session_id}] Client disconnected mid-stream, "
                                "stopping iteration."
                            )
                            break
                        # Latch the conductor's id into the relay box on the
                        # first event that carries one (typically the first
                        # ContentEvent / ThoughtEvent).  Sub-agent frames are
                        # then attributed to this parent_message_id.
                        if (
                            parent_message_id_box is not None
                            and parent_message_id_box.get("value") is None
                            and getattr(event, "llm_message_id", None) is not None
                        ):
                            parent_message_id_box["value"] = event.llm_message_id
                        await self._handle_agent_event(event)

            logger.debug(f"[Session {self.session_id}] Streaming complete.")

        except Exception as e:
            if not self._is_connected:
                logger.debug(
                    f"[Session {self.session_id}] Streaming interrupted by disconnect: {e}"
                )
                return
            logger.error(
                f"[Session {self.session_id}] Error during streaming: {e}",
                exc_info=True,
            )
            await self._send_safe(
                msg_type="SYNC_CONTENT",
                data={"error": f"Error during processing: {e}"},
            )

    async def _handle_agent_event(self, event: Any) -> None:
        """Handle a single agent event and send appropriate WebSocket message."""

        # Ensure ASYNC_START is sent once we have message IDs
        if getattr(event, "user_message_id", None) is not None and not hasattr(
            self, "_sent_start"
        ):
            await self._send_safe(
                msg_type="ASYNC_START",
                content="",
                data={"message_id": event.llm_message_id},
            )
            self._sent_start = True

        # Handle event types
        if isinstance(event, ThoughtEvent):
            await self._send_safe(
                msg_type="ASYNC_THOUGHT",
                content=event.thought,
                data={"message_id": event.llm_message_id, **event.metadata},
            )

        elif isinstance(event, ContentEvent):
            if event.content:
                await self._send_safe(
                    msg_type="ASYNC_CONTENT",
                    content=event.content,
                    data={"message_id": event.llm_message_id},
                )

        elif isinstance(event, SourceEvent):
            if event.sources:
                await self._send_safe(
                    msg_type="ASYNC_SOURCES",
                    content="",
                    data={
                        "message_id": event.llm_message_id,
                        "sources": [s.to_dict() for s in event.sources],
                    },
                )

        elif isinstance(event, ApprovalNeededEvent):
            await self._send_safe(
                msg_type="ASYNC_APPROVAL_NEEDED",
                content="",
                data={
                    "message_id": event.llm_message_id,
                    "pending_tool_call": event.pending_tool_call,
                    "tool_name": getattr(event, "tool_name", None),
                    "tool_description": getattr(event, "tool_description", None),
                    "tool_arguments": getattr(event, "tool_arguments", None),
                },
            )

        elif isinstance(event, ApprovalResultEvent):
            await self._send_safe(
                msg_type="ASYNC_APPROVAL_RESULT",
                content="",
                data={
                    "message_id": event.llm_message_id,
                    "decision": event.decision,
                    "pending_tool_call": event.pending_tool_call,
                },
            )

        elif isinstance(event, ResumeEvent):
            await self._send_safe(
                msg_type="ASYNC_RESUME",
                content="",
                data={"message_id": event.llm_message_id},
            )

        elif isinstance(event, ErrorEvent):
            await self._send_safe(
                msg_type="ASYNC_ERROR",
                content="",
                data={
                    "error": event.error or "Unknown error",
                    "message_id": event.llm_message_id,
                    "metadata": event.metadata,
                },
            )
            if hasattr(self, "_sent_start"):
                delattr(self, "_sent_start")

        elif isinstance(event, FinalEvent):
            sources_payload = [s.to_dict() for s in event.sources]
            # A rejected request ends with its own message. An approved one is followed
            # by an answer, which has the decision as well, but is not about it.
            decision = (event.metadata or {}).get("approval_decision")
            rejected = decision if decision == "rejected" else None
            await self._send_safe(
                msg_type="ASYNC_FINISH",
                content=event.accumulated_content or event.content,
                data={
                    "sources": sources_payload,
                    "message_id": event.llm_message_id,
                    "timeline": (
                        event.metadata.get("timeline", [])
                        if isinstance(event.metadata, dict)
                        else []
                    ),
                    "context_status": (
                        event.metadata.get("context_status")
                        if isinstance(event.metadata, dict)
                        else None
                    ),
                    "approval_decision": rejected,
                },
            )
            if hasattr(self, "_sent_start"):
                delattr(self, "_sent_start")

        else:
            # Legacy path for frameworks yielding UnifiedStreamResponse
            if hasattr(event, "content") and event.content:
                await self._send_safe(
                    msg_type="ASYNC_CONTENT",
                    content=str(event.content),
                    data={"message_id": getattr(event, "llm_message_id", None)},
                )

            if getattr(event, "is_complete", False):
                sources_payload = []
                if hasattr(event, "sources") and event.sources:
                    sources_payload = [s.to_dict() for s in event.sources]

                await self._send_safe(
                    msg_type="ASYNC_FINISH",
                    content=getattr(event, "accumulated_content", ""),
                    data={
                        "sources": sources_payload,
                        "message_id": getattr(event, "llm_message_id", None),
                        "timeline": (
                            event.metadata.get("timeline", [])
                            if isinstance(getattr(event, "metadata", None), dict)
                            else []
                        ),
                    },
                )
                if hasattr(self, "_sent_start"):
                    delattr(self, "_sent_start")

    # -------------------------------------------------------------------------
    #  Approval workflow
    # -------------------------------------------------------------------------

    async def _handle_approval_decision(
        self, payload: dict[str, Any], *, background: bool = False
    ) -> None:
        """Resolve a waiting delegate inline, or queue the conductor's resume."""
        approved: bool = bool(payload.get("approval_decision"))
        # The history has relay IDs, and the frames of this socket have bare ones.
        llm_msg_id = primary_key(str(payload.get("llm_message_id")))

        if llm_msg_id is None:
            await self._send_safe(
                msg_type="SYNC_CONTENT",
                data={"error": "llm_message_id missing in approval payload"},
            )
            return

        prompt = payload.get("approval_id")
        prompt = None if prompt is None else str(prompt)
        delegate = next(
            (key for key in self._pending_approvals if key[0] == llm_msg_id), None
        )
        if prompt is not None or delegate is not None:
            await self._answer_delegate(delegate, prompt, llm_msg_id, approved)
            return

        await self._submit_turn(
            partial(self._resume_after_approval, llm_msg_id, approved),
            background=background,
        )

    async def _answer_delegate(
        self,
        delegate: tuple[int, int] | None,
        prompt: str | None,
        llm_msg_id: int,
        approved: bool,
    ) -> None:
        """Pass the decision to ``delegate``, if it asked with this very ``prompt``.

        The approval lock permits just one prompt at a time, and the next can be about
        another call. A second answer to an earlier one decides nothing.
        """
        if prompt in self._answered_prompts:
            return
        if delegate is None or prompt != self._open_prompt:
            await self._report_closed_request(llm_msg_id)
            if delegate is None or prompt is not None:
                return
            # The client does not know prompts by their ID, and would not answer any
            # better later on. So nothing is approved, and the turn goes on.
            approved = False
        self._answered_prompts.add(self._open_prompt)
        await self._send_safe(
            msg_type="ASYNC_APPROVAL_RESULT",
            data={
                "message_id": llm_msg_id,
                "decision": "approved" if approved else "rejected",
                "requesting_agent_id": delegate[1],
            },
        )
        future = self._pending_approvals.get(delegate)
        if (
            future is not None and not future.done()
        ):  # The turn can be cancelled by now.
            future.set_result({"approved": approved, "llm_message_id": llm_msg_id})

    async def _find_request(self, llm_msg_id: int) -> ChatMessage | None:
        """The message that asked for approval, if the user may answer it here.

        A new chat has its conversation from the first question on, and the client does
        not hear which one. So a socket that comes back without one finds it by the
        message. Nothing of a chat without an account is stored.
        """
        if not self.user_id:
            return None
        request = await database_sync_to_async(ConversationService.find_request)(
            self.scope["user"], llm_msg_id, document=self.document, corpus=self.corpus
        )
        if request is None or self.conversation_id not in (
            None,
            request.conversation_id,
        ):
            return None
        return request

    async def _report_closed_request(self, llm_msg_id: int) -> None:
        """Tell the client what was decided, or that nobody can decide it any more."""
        request = await self._find_request(llm_msg_id)
        manager = getattr(self.agent, "conversation_manager", None)
        if request is None and isinstance(manager, CoreConversationManager):
            request = await manager.find_request(llm_msg_id)
        decision = ((request and request.data) or {}).get("approval_decision")
        if decision:
            await self._send_safe(
                msg_type="ASYNC_APPROVAL_RESULT",
                content=REQUEST_DECIDED_TEXT.format(decision=decision),
                data={
                    "message_id": llm_msg_id,
                    "decision": decision,
                    # Nothing follows, as it does after a decision that counts.
                    "already_decided": True,
                },
            )
            return
        await self._send_safe(
            msg_type="ASYNC_ERROR",
            data={
                "error": REQUEST_CLOSED_TEXT,
                "error_type": WS_ERROR_REQUEST_CLOSED,
                "message_id": llm_msg_id,
            },
        )

    async def _resume_after_approval(self, llm_msg_id: int, approved: bool) -> None:
        """Continue a turn that paused for approval of the conductor's own tool.

        An earlier connection may have asked. The request is stored with its message, so
        a new agent for the same chat can go on with it.
        """
        if self.agent is None:
            request = await self._find_request(llm_msg_id)
            if request is not None:
                # The client shows this chat, so the next question belongs there too.
                self.conversation_id = request.conversation_id
            waits = MessageState.AWAITING_APPROVAL
            if request is None or (request.data or {}).get("state") != waits:
                await self._report_closed_request(llm_msg_id)
                return
            await self._initialize_agent()
        elif not await self._agent_fits():
            # This is still the turn that the delegation tools were meant for.
            await self._initialize_agent(extra_tools=self._delegation_tools)

        # Same VCR wrap as _stream_agent_response so the approval-resume
        # leg also replays cassette traffic when OC_LLM_VCR_MODE is set.
        # Lazy import: see _stream_agent_response for rationale (vcrpy is a
        # dev/CI dep we don't want imported on the production cold path).
        from opencontractserver.utils.vcr_replay import maybe_vcr_cassette

        answered = False
        try:
            with maybe_vcr_cassette():
                stream = cast(CoreAgent, self.agent).resume_with_approval(
                    llm_msg_id, approved, stream=True
                )
                async with aclosing(stream) as events:
                    async for event in events:
                        answered = True
                        if not self._is_connected:
                            logger.debug(
                                f"[Session {self.session_id}] Client disconnected during approval stream."
                            )
                            break
                        await self._handle_agent_event(event)
            if not answered:  # Another connection was faster.
                await self._report_closed_request(llm_msg_id)

        except RequestClosed:
            await self._report_closed_request(llm_msg_id)
        except Exception as e:
            if not self._is_connected:
                logger.debug(
                    f"[Session {self.session_id}] Approval stream interrupted by disconnect."
                )
                return
            logger.error(
                f"[Session {self.session_id}] Approval resume error: {e}",
                exc_info=True,
            )
            await self._send_safe(
                msg_type="SYNC_CONTENT",
                data={"error": f"Failed to resume after approval: {e}"},
            )

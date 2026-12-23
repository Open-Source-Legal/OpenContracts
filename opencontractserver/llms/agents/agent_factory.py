"""Unified agent factory that can create agents for different frameworks."""

import logging
from collections.abc import Sequence
from typing import Any, Callable, Optional, Union

from channels.db import database_sync_to_async
from django.conf import settings

from opencontractserver.conversations.models import ChatMessage, Conversation
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.llms.agents.core_agents import (
    CoreAgent,
    _is_public,
    get_default_config,
)
from opencontractserver.llms.llm_registry import resolve_model_spec
from opencontractserver.llms.tools.tool_factory import (
    CoreTool,
    UnifiedToolFactory,
    build_inject_params_for_context,
)
from opencontractserver.llms.types import AgentFramework
from opencontractserver.pipeline.utils import get_default_llm_spec
from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization.corpus_actions import RunScope
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.tools import as_core_tool

logger = logging.getLogger(__name__)


async def _user_has_write_permission(
    user_id: Optional[int],
    resource: Optional[Union[Document, Corpus]],
) -> bool:
    """
    Check if user has WRITE (CRUD) permission on the resource.

    Args:
        user_id: The user's ID, or None for anonymous users
        resource: The Document or Corpus to check permissions on

    Returns:
        True if user has write permission, False otherwise
    """
    if resource is None:
        return False

    if user_id is None:
        # Anonymous users never have write permission
        return False

    from django.contrib.auth import get_user_model

    User = get_user_model()

    try:
        user = await User.objects.aget(pk=user_id)
    except User.DoesNotExist:
        return False

    # Use database_sync_to_async since user_can is synchronous
    return await database_sync_to_async(BaseService.user_has)(
        resource, user, PermissionTypes.CRUD
    )


async def _may_receive_personal_memory(config) -> bool:
    """Whether this agent may be given its user's personal memory.

    Personal memory is distilled from a user's private chats, so it may only
    go where nobody else reads the reply. Two things must hold:

    * the caller opted in (``AgentConfig.personal_memory``). Interactive chat
      does; automated runs, whose output other people read, do not.
    * the conversation is the user's alone. A new one will be. One being
      resumed must be a chat the user created that is neither public nor
      shared (``ConversationService.is_private_chat_of``).
    """
    user_id = getattr(config, "user_id", None)
    if user_id is None or not getattr(config, "personal_memory", False):
        return False

    conversation_id = getattr(config, "conversation_id", None) or getattr(
        getattr(config, "conversation", None), "id", None
    )
    if conversation_id is None:
        return True

    from opencontractserver.conversations.services import ConversationService

    return await database_sync_to_async(ConversationService.is_private_chat_of)(
        conversation_id, user_id
    )


async def _inject_corpus_memory(corpus_obj, config) -> None:
    """Queue the corpus's memory for the agent's system prompt.

    Two memories exist (``opencontractserver/agents/memory.py``). The shared
    one goes to every agent on this corpus. The personal one of
    ``config.user_id`` goes only to an agent that
    ``_may_receive_personal_memory`` allows. Each is queued on
    ``config.computed_context``, which
    :meth:`AgentConfig.resolve_system_prompt` appends to the system prompt
    once the persona default has been resolved.  Silently logs and skips on
    any failure so agent creation is never blocked.

    Note: ``query=config.system_prompt`` is used as the relevance signal
    for section selection.  The user's actual question would be a better
    signal, but it is not available at factory-creation time.  At this point
    ``system_prompt`` holds the caller-supplied prompt, or ``None`` when the
    caller supplied none and the persona default has yet to be resolved.

    **Security / prompt-injection warning**: memory is text injected verbatim
    into the system prompt. Shared memory can be written by anyone with write
    access to the corpus, so treat it as untrusted input from those people.
    Personal memory is distilled from the user's own private chats, and only
    that user can edit it.

    Args:
        corpus_obj: The Corpus instance (must have ``memory_enabled=True``).
        config: The AgentConfig whose computed context will be extended.
    """
    try:
        from opencontractserver.agents.memory import (
            format_memory_for_prompt,
            get_memory_for_injection,
        )

        query = config.system_prompt or ""
        readers = [None]
        if await _may_receive_personal_memory(config):
            readers.append(config.user_id)
        for owner_id in readers:
            memory_content = await get_memory_for_injection(
                corpus_obj, query=query, owner_id=owner_id
            )
            if memory_content:
                config.add_computed_context(
                    format_memory_for_prompt(
                        memory_content, personal=owner_id is not None
                    )
                )
    except Exception:
        logger.warning(
            "Failed to inject corpus memory for corpus %s",
            corpus_obj.id,
            exc_info=True,
        )


async def _corpus_current_through(corpus_obj) -> str | None:
    """Latest source-retrieval date across a corpus's current documents.

    Read from ``Document.custom_meta["retrieved_at"]``, which the authority
    ingestion path stamps per record. Returns ``None`` when nothing in the
    corpus carries one — most corpora do not, and inventing a currency date
    would be worse than omitting it.
    """
    from asgiref.sync import sync_to_async

    def _compute() -> str | None:
        latest: str | None = None
        for meta in (
            corpus_obj._get_active_documents(include_caml=True)
            .exclude(custom_meta=None)
            .values_list("custom_meta", flat=True)
            .iterator()
        ):
            if not isinstance(meta, dict):
                continue
            retrieved = meta.get("retrieved_at")
            if isinstance(retrieved, str) and (latest is None or retrieved > latest):
                latest = retrieved
        return latest

    try:
        return await sync_to_async(_compute, thread_sensitive=True)()
    except Exception:
        logger.warning(
            "Failed to compute corpus currency for corpus %s",
            getattr(corpus_obj, "id", None),
            exc_info=True,
        )
        return None


async def _inject_temporal_grounding(config, corpus_obj=None) -> None:
    """Give the agent a computed 'now' instead of letting it invent one.

    Nothing else in the stack tells an agent what today's date is, so when a
    prompt asks it to state an analysis date it answers from training data. On
    a question about July 2026 authorities the orchestrator reported "as of
    June 2024" — substantively right, and immediately untrustworthy. A wrong
    analysis date discredits correct temporal reasoning.

    The block below is deterministic: a timestamp taken here, and a corpus
    currency read from stamped source metadata. It also forces apart the two
    date pairs that temporal legal questions turn on — the date the question
    asks about versus the date the research ran, and when an authority was
    *approved* versus when it became *effective*.

    The block is queued on ``config.computed_context`` rather than appended to
    ``config.system_prompt``; the core factories fold it in after resolving the
    persona default (see :meth:`AgentConfig.resolve_system_prompt`).
    """
    from django.utils import timezone

    try:
        lines = [
            "",
            "",
            "## Temporal grounding (computed — do not infer dates)",
            "",
            f"- Research performed at: {timezone.now().isoformat()}",
        ]
        if corpus_obj is not None:
            currency = await _corpus_current_through(corpus_obj)
            if currency:
                lines.append(
                    f"- Corpus current through: {currency} "
                    "(latest source retrieval in this corpus; other corpora "
                    "in a group may differ)"
                )
        lines.extend(
            [
                "",
                "You have no other knowledge of the current date. Never state "
                "or imply an analysis / 'as of' date from your own knowledge "
                "or training data — quote 'Research performed at' when the "
                "analysis itself needs a date, and omit an 'as of' claim "
                "entirely rather than guessing.",
                "",
                "Keep these distinct and never conflate them:",
                "- the date the question asks about vs the date the research ran;",
                "- when an authority was APPROVED vs when it became EFFECTIVE "
                "(an approval does not make a rule operative — cite the "
                "effective date for what applied on a given day).",
            ]
        )
        config.add_computed_context("\n".join(lines))
    except Exception:
        logger.warning("Failed to inject temporal grounding", exc_info=True)


class UnifiedAgentFactory:
    """Factory that creates agents using different frameworks with a common interface."""

    @staticmethod
    async def create_document_agent(
        document: Union[str, int, Document],
        corpus: Optional[Union[str, int, Corpus]] = None,
        framework: AgentFramework = AgentFramework.PYDANTIC_AI,
        user_id: Optional[int] = None,
        # Enhanced conversation management
        conversation: Optional[Conversation] = None,
        conversation_id: Optional[int] = None,
        loaded_messages: Optional[list[ChatMessage]] = None,
        # Configuration options
        model: Optional[str] = None,
        agent_preferred_llm: Optional[str] = None,
        system_prompt: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        streaming: Optional[bool] = None,
        embedder_path: Optional[str] = None,
        tools: Optional[list[Union[CoreTool, Callable, str]]] = None,
        store_user_messages: Optional[bool] = None,
        store_llm_messages: Optional[bool] = None,
        # Legacy compatibility
        override_conversation: Optional[Conversation] = None,
        override_system_prompt: Optional[str] = None,
        **kwargs,
    ) -> CoreAgent:
        """Create a document agent using the specified framework.

        Args:
            document: Document ID or instance
            framework: Which agent framework to use
            user_id: Optional user ID for message attribution
            conversation: Optional existing conversation object
            conversation_id: Optional existing conversation ID
            loaded_messages: Optional existing messages to load
            model: Optional model name (e.g., "gpt-4o-mini")
            system_prompt: Optional custom system prompt
            temperature: Optional temperature for response generation
            max_tokens: Optional maximum tokens in response
            streaming: Optional enable/disable streaming
            embedder_path: Optional embedder path
            tools: Optional list of tools (CoreTool instances, functions, or tool names)
            store_user_messages: Optional enable/disable storing user messages
            store_llm_messages: Optional enable/disable storing LLM messages
            override_conversation: Legacy parameter (use 'conversation' instead)
            override_system_prompt: Legacy parameter (use 'system_prompt' instead)
            **kwargs: Additional framework-specific arguments

        Returns:
            CoreAgent: Framework-specific agent implementing the CoreAgent protocol
        """
        # Handle legacy parameter names
        if override_conversation and not conversation:
            conversation = override_conversation
        if override_system_prompt and not system_prompt:
            system_prompt = override_system_prompt

        persistence_flags: dict[str, bool] = {}
        if store_user_messages is not None:
            persistence_flags["store_user_messages"] = store_user_messages
        if store_llm_messages is not None:
            persistence_flags["store_llm_messages"] = store_llm_messages

        # Extract deps-specific kwargs that shouldn't go to AgentConfig
        # These are passed directly to the agent's create method
        deps_kwargs: dict[str, Any] = {}
        for name in ("skip_approval_gate", "run_scope"):
            if name in kwargs:
                deps_kwargs[name] = kwargs.pop(name)

        # Extract create-specific kwargs that control tool selection mode.
        # restrict_tool_names: when provided, the agent is restricted to ONLY
        # these tool names (plus their runtime-context versions built by the
        # factory).  This prevents tool overload for automated corpus actions.
        create_kwargs: dict[str, Any] = {}
        if "restrict_tool_names" in kwargs:
            create_kwargs["restrict_tool_names"] = kwargs.pop("restrict_tool_names")

        # ``extra_system_context`` APPENDS to the persona instead of replacing
        # it (AgentConfiguration.system_instructions_mode == "EXTEND"). Popped
        # here so it never reaches AgentConfig as a field, and queued below
        # through ``add_computed_context`` — the same channel corpus memory and
        # temporal grounding use, which drains AFTER persona resolution.
        # Assigning to ``system_prompt`` instead would consume the "caller
        # supplied no prompt" signal and silently discard the persona, which is
        # precisely bug #2247.
        extra_system_context = kwargs.pop("extra_system_context", None)
        # Back-compat: `restrict_tools=True` without names does nothing useful
        kwargs.pop("restrict_tools", None)

        # Resolve privacy status (best-effort – failures default to private).
        # We do this BEFORE building ``AgentConfig`` so the corpus's
        # ``preferred_llm`` can feed into the model resolver below.
        try:
            doc_obj = (
                document
                if isinstance(document, Document)
                else await Document.objects.aget(id=document)
            )
            corpus_obj = None
            if corpus is not None:
                corpus_obj = (
                    corpus
                    if isinstance(corpus, Corpus)
                    else await Corpus.objects.aget(id=corpus)
                )
        except (Document.DoesNotExist, Corpus.DoesNotExist):
            # Re-raise these exceptions so callers can handle them appropriately
            raise
        except Exception:
            # For other exceptions (e.g., network errors), default to private
            doc_obj = None
            corpus_obj = None

        # Resolve the LLM model spec via the canonical priority chain:
        #   explicit call arg → per-agent override → corpus default → settings.
        # ``model=`` is reserved for per-call overrides; the persisted
        # per-agent override (``AgentConfiguration.preferred_llm``) flows
        # in via ``agent_preferred_llm=`` so a per-call ``model=`` still
        # wins.  ``model_name`` is popped from kwargs so it can never
        # collide with the explicit ``model_name=`` kwarg the factory
        # already passes to ``get_default_config`` below.
        kwarg_model_name = kwargs.pop("model_name", None)
        resolved_model = resolve_model_spec(
            explicit=model or kwarg_model_name,
            agent_preferred=agent_preferred_llm,
            corpus_preferred=getattr(corpus_obj, "preferred_llm", None),
            # Install-wide default configured by superusers in the admin
            # System Settings UI (PipelineSettings.default_llm). Read through
            # database_sync_to_async because this runs in an async context;
            # resolve_model_spec itself stays ORM-free.
            settings_default=await database_sync_to_async(get_default_llm_spec)(),
        )

        config = get_default_config(
            user_id=user_id,
            model_name=resolved_model,
            system_prompt=system_prompt,
            temperature=temperature or kwargs.get("temperature", 0.7),
            max_tokens=max_tokens,
            streaming=(
                streaming if streaming is not None else kwargs.get("streaming", True)
            ),
            conversation=conversation,
            conversation_id=conversation_id,
            loaded_messages=loaded_messages,
            embedder_path=embedder_path,
            tools=tools or [],
            **persistence_flags,
            **kwargs,
        )

        # --------------------------------------------------------------
        # Public corpus/document ⇒ strip approval-gated tools
        # --------------------------------------------------------------

        if extra_system_context:
            config.add_computed_context(extra_system_context)

        # Corpus memory injection
        if corpus_obj and getattr(corpus_obj, "memory_enabled", False):
            await _inject_corpus_memory(corpus_obj, config)

        # Every agent gets a computed 'now'; without it they date their own
        # analysis from training data.
        await _inject_temporal_grounding(config, corpus_obj)

        public_context = _is_public(doc_obj) or (corpus_obj and _is_public(corpus_obj))

        # Check user's write permission on document (for filtering write tools)
        has_write_permission = await _user_has_write_permission(user_id, doc_obj)

        filtered_tools: list[Union[CoreTool, Callable, str]] = []
        if tools:
            for t in tools:
                if public_context and isinstance(t, CoreTool) and t.requires_approval:
                    logger.warning(
                        "Skipping approval-required tool '%s' for public context",
                        t.name,
                    )
                    continue
                # Filter out corpus-dependent tools when no corpus provided
                if corpus is None and isinstance(t, CoreTool) and t.requires_corpus:
                    logger.info(
                        "Skipping corpus-required tool '%s' - no corpus provided for document agent",
                        t.name,
                    )
                    continue
                # Filter out write tools if user lacks write permission
                if (
                    not has_write_permission
                    and isinstance(t, CoreTool)
                    and t.requires_write_permission
                ):
                    logger.info(
                        "Skipping write tool '%s' - user %s lacks WRITE permission on document %s",
                        t.name,
                        user_id,
                        doc_obj.id if doc_obj else "unknown",
                    )
                    continue
                filtered_tools.append(t)
        tools = filtered_tools

        # Keep config in sync so downstream logic respects the filtered list
        config.tools = tools

        # Convert tools to framework-specific format with context injection
        framework_tools = (
            _convert_tools_for_framework(
                tools,
                framework,
                document_id=doc_obj.id if doc_obj else None,
                corpus_id=corpus_obj.id if corpus_obj else None,
                user_id=user_id,
                corpus_action_id=config.corpus_action_id,
                **{k: v for k, v in deps_kwargs.items() if k == "run_scope"},
            )
            if tools
            else []
        )

        if framework == AgentFramework.PYDANTIC_AI:
            from opencontractserver.llms.agents.pydantic_ai_agents import (
                PydanticAIDocumentAgent,
            )

            return await PydanticAIDocumentAgent.create(
                document,
                corpus,
                config,
                framework_tools,
                **deps_kwargs,
                **create_kwargs,
            )
        else:
            raise ValueError(f"Unsupported framework: {framework}")

    @staticmethod
    async def create_corpus_agent(
        corpus: Union[str, int, Corpus],
        framework: AgentFramework = AgentFramework.PYDANTIC_AI,
        user_id: Optional[int] = None,
        # Enhanced conversation management
        conversation: Optional[Conversation] = None,
        conversation_id: Optional[int] = None,
        loaded_messages: Optional[list[ChatMessage]] = None,
        # Configuration options
        model: Optional[str] = None,
        agent_preferred_llm: Optional[str] = None,
        system_prompt: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        streaming: Optional[bool] = None,
        embedder_path: Optional[str] = None,
        tools: Optional[list[Union[CoreTool, Callable, str]]] = None,
        store_user_messages: Optional[bool] = None,
        store_llm_messages: Optional[bool] = None,
        # Legacy compatibility
        override_conversation: Optional[Conversation] = None,
        override_system_prompt: Optional[str] = None,
        **kwargs,
    ) -> CoreAgent:
        """Create a corpus agent using the specified framework.

        Args:
            corpus: Corpus ID or instance
            framework: Which agent framework to use
            user_id: Optional user ID for message attribution
            conversation: Optional existing conversation object
            conversation_id: Optional existing conversation ID
            loaded_messages: Optional existing messages to load
            model: Optional model name (e.g., "gpt-4o-mini")
            system_prompt: Optional custom system prompt
            temperature: Optional temperature for response generation
            max_tokens: Optional maximum tokens in response
            streaming: Optional enable/disable streaming
            embedder_path: Optional embedder path
            tools: Optional list of tools (CoreTool instances, functions, or tool names)
            store_user_messages: Optional enable/disable storing user messages
            store_llm_messages: Optional enable/disable storing LLM messages
            override_conversation: Legacy parameter (use 'conversation' instead)
            override_system_prompt: Legacy parameter (use 'system_prompt' instead)
            **kwargs: Additional framework-specific arguments

        Returns:
            CoreAgent: Framework-specific agent implementing the CoreAgent protocol
        """
        # Handle legacy parameter names
        if override_conversation and not conversation:
            conversation = override_conversation
        if override_system_prompt and not system_prompt:
            system_prompt = override_system_prompt

        persistence_flags = {}
        if store_user_messages is not None:
            persistence_flags["store_user_messages"] = store_user_messages
        if store_llm_messages is not None:
            persistence_flags["store_llm_messages"] = store_llm_messages

        # Extract deps-specific kwargs that shouldn't go to AgentConfig
        # These are passed directly to the agent's create method
        deps_kwargs: dict[str, Any] = {}
        for name in ("skip_approval_gate", "run_scope"):
            if name in kwargs:
                deps_kwargs[name] = kwargs.pop(name)

        # Mirror the document path: ``restrict_tool_names`` constrains the
        # final tool set to just the named tools (used by deep-research and
        # other automated corpus agents that want a strict tool surface).
        create_kwargs: dict[str, Any] = {}
        if "restrict_tool_names" in kwargs:
            create_kwargs["restrict_tool_names"] = kwargs.pop("restrict_tool_names")

        # ``extra_system_context`` APPENDS to the persona instead of replacing
        # it (AgentConfiguration.system_instructions_mode == "EXTEND"). Popped
        # here so it never reaches AgentConfig as a field, and queued below
        # through ``add_computed_context`` — the same channel corpus memory and
        # temporal grounding use, which drains AFTER persona resolution.
        # Assigning to ``system_prompt`` instead would consume the "caller
        # supplied no prompt" signal and silently discard the persona, which is
        # precisely bug #2247.
        extra_system_context = kwargs.pop("extra_system_context", None)

        # Resolve corpus first so its ``preferred_llm`` can feed into the
        # model resolver below.
        try:
            corpus_obj = (
                corpus
                if isinstance(corpus, Corpus)
                else await Corpus.objects.aget(id=corpus)
            )
        except Corpus.DoesNotExist:
            # Re-raise this exception so callers can handle it appropriately
            raise
        except Exception:
            # For other exceptions (e.g., network errors), default to private
            corpus_obj = None

        # Resolve the LLM model spec via the canonical priority chain:
        #   explicit call arg → per-agent override → corpus default → settings.
        # ``model=`` is reserved for per-call overrides; the persisted
        # per-agent override (``AgentConfiguration.preferred_llm``) flows
        # in via ``agent_preferred_llm=`` so a per-call ``model=`` still
        # wins.  ``model_name`` is popped from kwargs so it can never
        # collide with the explicit ``model_name=`` kwarg the factory
        # already passes to ``get_default_config`` below.
        kwarg_model_name = kwargs.pop("model_name", None)
        resolved_model = resolve_model_spec(
            explicit=model or kwarg_model_name,
            agent_preferred=agent_preferred_llm,
            corpus_preferred=getattr(corpus_obj, "preferred_llm", None),
            # Install-wide default configured by superusers in the admin
            # System Settings UI (PipelineSettings.default_llm). Read through
            # database_sync_to_async because this runs in an async context;
            # resolve_model_spec itself stays ORM-free.
            settings_default=await database_sync_to_async(get_default_llm_spec)(),
        )

        config = get_default_config(
            user_id=user_id,
            model_name=resolved_model,
            system_prompt=system_prompt,
            temperature=temperature or kwargs.get("temperature", 0.7),
            max_tokens=max_tokens,
            streaming=(
                streaming if streaming is not None else kwargs.get("streaming", True)
            ),
            conversation=conversation,
            conversation_id=conversation_id,
            loaded_messages=loaded_messages,
            embedder_path=embedder_path,
            tools=tools or [],
            **persistence_flags,
            **kwargs,
        )

        # --------------------------------------------------------------
        # Public corpus/document ⇒ strip approval-gated tools
        # --------------------------------------------------------------

        if extra_system_context:
            config.add_computed_context(extra_system_context)

        # Corpus memory injection
        if corpus_obj and getattr(corpus_obj, "memory_enabled", False):
            await _inject_corpus_memory(corpus_obj, config)

        # Every agent gets a computed 'now'; without it they date their own
        # analysis from training data.
        await _inject_temporal_grounding(config, corpus_obj)

        public_context = _is_public(corpus_obj)

        # Check user's write permission on corpus (for filtering write tools)
        has_write_permission = await _user_has_write_permission(user_id, corpus_obj)

        filtered_tools: list[Union[CoreTool, Callable, str]] = []
        if tools:
            for t in tools:
                if public_context and isinstance(t, CoreTool) and t.requires_approval:
                    logger.warning(
                        "Skipping approval-required tool '%s' for public context",
                        t.name,
                    )
                    continue
                # Filter out write tools if user lacks write permission
                if (
                    not has_write_permission
                    and isinstance(t, CoreTool)
                    and t.requires_write_permission
                ):
                    logger.info(
                        "Skipping write tool '%s' - user %s lacks WRITE permission on corpus %s",
                        t.name,
                        user_id,
                        corpus_obj.id if corpus_obj else "unknown",
                    )
                    continue
                filtered_tools.append(t)
        tools = filtered_tools

        # Keep config in sync so downstream logic respects the filtered list
        config.tools = tools

        # Convert tools to framework-specific format with context injection
        # Note: document_id is None for corpus agents (no specific document)
        framework_tools = (
            _convert_tools_for_framework(
                tools,
                framework,
                document_id=None,
                corpus_id=corpus_obj.id if corpus_obj else None,
                user_id=user_id,
                corpus_action_id=config.corpus_action_id,
                conversation_id=getattr(config, "conversation_id", None)
                or getattr(getattr(config, "conversation", None), "id", None),
                **{k: v for k, v in deps_kwargs.items() if k == "run_scope"},
            )
            if tools
            else []
        )

        if framework == AgentFramework.PYDANTIC_AI:
            from opencontractserver.llms.agents.pydantic_ai_agents import (
                PydanticAICorpusAgent,
            )

            return await PydanticAICorpusAgent.create(
                corpus, config, framework_tools, **deps_kwargs, **create_kwargs
            )
        else:
            raise ValueError(f"Unsupported framework: {framework}")


def _convert_tools_for_framework(
    tools: Sequence[Union[CoreTool, Callable, str]],
    framework: AgentFramework,
    *,
    document_id: int | None = None,
    corpus_id: int | None = None,
    user_id: int | None = None,
    corpus_action_id: int | None = None,
    conversation_id: int | None = None,
    run_scope: RunScope | None = None,
) -> list:
    """Convert tools to framework-specific format with context injection.

    Args:
        tools: List of CoreTool instances, functions, or tool names
        framework: Target framework
        document_id: Document ID to inject into tools that accept it
        corpus_id: Corpus ID to inject into tools that accept it
        user_id: User ID to inject for every actor-identity param named in
            ``TOOL_ACTOR_IDENTITY_PARAMS`` (``constants/tools.py``)
        corpus_action_id: CorpusAction ID to inject into tools that accept it
        conversation_id: Conversation ID to inject into tools that accept it
        run_scope: Limits of an unattended run, None for a chat

    Returns:
        List of framework-specific tools
    """
    framework_tools = []

    for tool in tools:
        if isinstance(tool, CoreTool) or callable(tool):
            tool = as_core_tool(tool)
        elif isinstance(tool, str):
            logger.debug(f"Tool name '{tool}' will be resolved by framework")
            continue
        else:
            logger.warning(f"Ignoring invalid tool: {tool}")
            continue
        inject_params = build_inject_params_for_context(
            tool,
            document_id,
            corpus_id,
            user_id,
            corpus_action_id,
            conversation_id,
            run_scope,
        )
        framework_tools.append(
            UnifiedToolFactory.create_tool(tool, framework, inject_params=inject_params)
        )

    return framework_tools


# Enhanced convenience functions that maintain backward compatibility
async def create_document_agent(
    document: Union[str, int, Document],
    framework: Union[AgentFramework, str, None] = None,
    user_id: Optional[int] = None,
    conversation: Optional[Conversation] = None,
    conversation_id: Optional[int] = None,
    loaded_messages: Optional[list[ChatMessage]] = None,
    embedder_path: Optional[str] = None,
    # Legacy compatibility
    override_conversation: Optional[Conversation] = None,
    override_system_prompt: Optional[str] = None,
    **kwargs,
) -> CoreAgent:
    """Create a document agent (enhanced backward compatibility wrapper).

    Args:
        document: Document ID or instance
        framework: Agent framework to use
        user_id: Optional user ID for message attribution
        conversation: Optional existing conversation object
        conversation_id: Optional existing conversation ID
        loaded_messages: Optional existing messages to load
        embedder_path: Optional embedder path
        override_conversation: Legacy parameter (use 'conversation' instead)
        override_system_prompt: Legacy parameter (use 'system_prompt' instead)
        **kwargs: Additional arguments passed to factory

    Returns:
        CoreAgent: Framework-specific agent
    """
    if framework is None:
        framework = getattr(
            settings, "LLMS_DOCUMENT_AGENT_FRAMEWORK", AgentFramework.PYDANTIC_AI
        )
    if isinstance(framework, str):
        framework = AgentFramework(framework)

    return await UnifiedAgentFactory.create_document_agent(
        document=document,
        framework=framework,
        user_id=user_id,
        conversation=conversation,
        conversation_id=conversation_id,
        loaded_messages=loaded_messages,
        embedder_path=embedder_path,
        override_conversation=override_conversation,
        override_system_prompt=override_system_prompt,
        **kwargs,
    )


async def create_corpus_agent(
    corpus: Union[str, int, Corpus],
    framework: Union[AgentFramework, str, None] = None,
    user_id: Optional[int] = None,
    conversation: Optional[Conversation] = None,
    conversation_id: Optional[int] = None,
    loaded_messages: Optional[list[ChatMessage]] = None,
    # Legacy compatibility
    override_conversation: Optional[Conversation] = None,
    override_system_prompt: Optional[str] = None,
    **kwargs,
) -> CoreAgent:
    """Create a corpus agent (enhanced backward compatibility wrapper).

    Args:
        corpus: Corpus ID or instance
        framework: Agent framework to use
        user_id: Optional user ID for message attribution
        conversation: Optional existing conversation object
        conversation_id: Optional existing conversation ID
        loaded_messages: Optional existing messages to load
        override_conversation: Legacy parameter (use 'conversation' instead)
        override_system_prompt: Legacy parameter (use 'system_prompt' instead)
        **kwargs: Additional arguments passed to factory

    Returns:
        CoreAgent: Framework-specific agent
    """
    if framework is None:
        framework = getattr(
            settings, "LLMS_CORPUS_AGENT_FRAMEWORK", AgentFramework.PYDANTIC_AI
        )
    if isinstance(framework, str):
        framework = AgentFramework(framework)

    return await UnifiedAgentFactory.create_corpus_agent(
        corpus=corpus,
        framework=framework,
        user_id=user_id,
        conversation=conversation,
        conversation_id=conversation_id,
        loaded_messages=loaded_messages,
        override_conversation=override_conversation,
        override_system_prompt=override_system_prompt,
        **kwargs,
    )

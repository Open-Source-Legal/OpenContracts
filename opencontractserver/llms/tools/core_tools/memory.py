"""Tools for reading and updating the shared corpus memory.

A corpus has a shared memory that people with write access add to. These
tools read and write that one. Each user also has a personal memory of the
corpus; it never passes through a tool, because a tool cannot tell whether
its caller's output stays with that user. It reaches an agent only through
the system prompt, and only in the user's own private chat. See
``opencontractserver/agents/memory.py``.
"""

from opencontractserver.shared.services import BaseService

from ._helpers import _db_sync_to_async


async def aget_corpus_memory(
    corpus_id: int,
    user_id: int,
    section: str = "",
) -> str:
    """Read the shared corpus memory document.

    Returns the full memory content or, if ``section`` is specified, only the
    matching section (e.g. "Collection Patterns" or "Query Patterns"). No
    user's personal memory is read here.

    Args:
        corpus_id: The corpus ID.
        user_id: The requesting user (injected from context).
        section: Optional section header to filter to.

    Returns:
        The memory document content, or a message if no memory exists.
    """
    from django.contrib.auth import get_user_model

    from opencontractserver.agents.memory import (
        read_memory_content,
        split_memory_sections,
    )
    from opencontractserver.corpuses.models import Corpus

    User = get_user_model()

    try:
        user = await User.objects.aget(pk=user_id)
    except User.DoesNotExist as exc:
        raise ValueError(f"User with id={user_id} does not exist.") from exc

    try:
        corpus = await _db_sync_to_async(
            lambda: BaseService.filter_visible(Corpus, user).get(pk=corpus_id)
        )()
    except Corpus.DoesNotExist as exc:
        raise ValueError(
            f"Corpus with id={corpus_id} does not exist or is not accessible."
        ) from exc

    if not corpus.memory_enabled:
        return "Memory is not enabled for this corpus."

    content = await read_memory_content(corpus)
    if not content:
        return "No memory document exists for this corpus yet."

    if not section:
        return content

    # Filter to the requested section
    sections = split_memory_sections(content)
    for s in sections:
        if s.lower().startswith(f"## {section.lower()}"):
            return s

    return f"Section '{section}' not found in memory document."


async def asuggest_memory_update(
    corpus_id: int,
    user_id: int,
    section: str,
    insight: str,
) -> str:
    """Suggest a new insight to add to the corpus memory document.

    The insight is appended to the specified section of the memory document.
    This allows agents to explicitly contribute learnings during a conversation.

    Every agent on the corpus receives the shared memory, so the tool is
    approval-gated in the registry (``requires_approval``): in a chat the
    person confirms each insight before it is written. Automated corpus
    actions, which the corpus owner configured, run pre-approved.

    Args:
        corpus_id: The corpus ID.
        user_id: The user performing the update.
        section: Which section to add to ("collection_patterns" or "query_patterns").
        insight: The insight text (formatted as ``- **Title**: Description``).

    Returns:
        Confirmation message.
    """
    from django.contrib.auth import get_user_model

    from opencontractserver.agents.memory import (
        get_or_create_memory_document,
        merge_curation_into_memory,
        read_memory_content,
        update_memory_content,
    )
    from opencontractserver.constants.agent_memory import MEMORY_INSIGHT_MAX_LENGTH
    from opencontractserver.corpuses.models import Corpus

    User = get_user_model()

    # Content validation
    insight = insight.strip()
    if not insight:
        return "Insight text cannot be empty."
    if len(insight) > MEMORY_INSIGHT_MAX_LENGTH:
        return (
            f"Insight exceeds maximum length of {MEMORY_INSIGHT_MAX_LENGTH} "
            f"characters ({len(insight)} provided). Please shorten the insight."
        )

    try:
        user = await User.objects.aget(pk=user_id)
    except User.DoesNotExist as exc:
        raise ValueError(f"User with id={user_id} does not exist.") from exc

    try:
        corpus = await _db_sync_to_async(
            lambda: BaseService.filter_visible(Corpus, user).get(pk=corpus_id)
        )()
    except Corpus.DoesNotExist as exc:
        raise ValueError(
            f"Corpus with id={corpus_id} does not exist or is not accessible."
        ) from exc

    # visible_to_user only checks read access; writing to memory requires CRUD.
    from opencontractserver.types.enums import PermissionTypes

    has_write = await _db_sync_to_async(BaseService.user_has)(
        corpus, user, PermissionTypes.CRUD
    )
    if not has_write:
        raise PermissionError(
            f"User does not have write permission on corpus {corpus_id}."
        )

    if not corpus.memory_enabled:
        return "Memory is not enabled for this corpus."

    # Ensure memory document exists
    await get_or_create_memory_document(corpus, user)

    current_content = await read_memory_content(corpus)

    # Route to the correct section (validate explicitly)
    normalized = section.lower().replace(" ", "_")
    valid_sections = {"collection_patterns", "query_patterns"}
    if normalized not in valid_sections:
        return (
            f"Invalid section '{section}'. "
            f"Must be one of: {', '.join(sorted(valid_sections))}"
        )

    collection = []
    query = []
    if normalized == "collection_patterns":
        collection = [insight]
    else:
        query = [insight]

    updated = merge_curation_into_memory(
        current_content=current_content,
        collection_patterns=collection,
        query_patterns=query,
        refinements=[],
    )
    await update_memory_content(corpus, updated, user)

    return f"Insight added to {section} section of corpus memory."

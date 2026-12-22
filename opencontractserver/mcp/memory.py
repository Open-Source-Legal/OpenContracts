"""Corpus memory for MCP clients.

A corpus has a shared memory and one private memory per user
(``opencontractserver/agents/memory.py``). An MCP client gets the memories its
caller may read, on request (``get_corpus_memory``) and, on a corpus-scoped
endpoint, with the handshake (``memory_instructions``).

``CorpusMemoryService`` decides who reads what. The caller is the user of the
verified bearer token, or anonymous. Nothing here takes the name of another
user, so there is no way to ask for someone else's notes.
"""

from __future__ import annotations

import textwrap
from typing import TYPE_CHECKING

from django.contrib.auth.models import AnonymousUser

from opencontractserver.agents.memory import fit_memory_for_injection
from opencontractserver.agents.services import CorpusMemoryService
from opencontractserver.constants.mcp import (
    MCP_MEMORY_CUT_NOTICE,
    MCP_PERSONAL_MEMORY_ABOUT,
    MCP_SHARED_MEMORY_ABOUT,
)
from opencontractserver.shared.services import BaseService

if TYPE_CHECKING:
    from opencontractserver.agents.services.corpus_memory_service import CorpusMemory
    from opencontractserver.users.types import UserOrAnonymous


def get_corpus_memory(corpus_slug: str, user: UserOrAnonymous | None = None) -> dict:
    """
    Get the memories of a corpus that the caller may read.

    Args:
        corpus_slug: Corpus identifier
        user: Optional authenticated user; defaults to AnonymousUser.

    Returns:
        Dict with the shared memory and the caller's personal memory, each with
        a description of whose it is. Both are ``None`` when memory is off for
        the corpus, and the personal one also for an anonymous caller.

    Raises:
        MemoryUnreadable: Storage failed. The client is told so, because an
            empty memory would read as "nothing recorded".
    """
    enabled, shared, personal = _readable_memories(corpus_slug, user)
    return {
        "corpus_slug": corpus_slug,
        "memory_enabled": enabled,
        "shared_memory": shared
        and {"about": MCP_SHARED_MEMORY_ABOUT, "content": shared.content},
        "personal_memory": personal
        and {"about": MCP_PERSONAL_MEMORY_ABOUT, "content": personal.content},
    }


def memory_instructions(corpus_slug: str, user: UserOrAnonymous | None = None) -> str:
    """The same memories as text for the agent's instructions, or ``""``."""
    _, shared, personal = _readable_memories(corpus_slug, user)
    blocks = [
        _quote(title, about, memory.content)
        for title, about, memory in (
            ("Your user's private notes", MCP_PERSONAL_MEMORY_ABOUT, personal),
            ("Shared memory", MCP_SHARED_MEMORY_ABOUT, shared),
        )
        if memory and memory.content
    ]
    return "\n\n".join(blocks)


def _readable_memories(
    corpus_slug: str, user: UserOrAnonymous | None
) -> tuple[bool, CorpusMemory | None, CorpusMemory | None]:
    """Whether memory is on, the shared memory and ``user``'s own.

    A slug is unique per creator only. ``get`` raises when the caller can see
    several corpuses with this one, so a memory is never taken from a guess.
    """
    from opencontractserver.corpuses.models import Corpus

    user = user or AnonymousUser()
    corpus = BaseService.filter_visible(Corpus, user).get(slug=corpus_slug)
    if not corpus.memory_enabled:
        return False, None, None
    return (
        True,
        CorpusMemoryService.get_memory(user, corpus.pk, personal=False),
        CorpusMemoryService.get_memory(user, corpus.pk, personal=True),
    )


def _quote(title: str, about: str, content: str) -> str:
    """One memory under a heading, with every line of it marked as quoted.

    Clients put instructions in the system prompt, and shared memory is written
    by other people. Quoting each line keeps a memory from passing for a heading,
    for the user's own notes or for this server's words.
    """
    shown = fit_memory_for_injection(content)
    if shown != content:
        about = f"{about} {MCP_MEMORY_CUT_NOTICE}"
    return f"## {title}\n{about}\n\n{textwrap.indent(shown, '> ', lambda _: True)}"

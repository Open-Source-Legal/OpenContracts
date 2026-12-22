"""Corpus memory for MCP clients.

A corpus has a shared memory and one private memory per user
(``opencontractserver/agents/memory.py``). An MCP client gets the memories its
caller may read on request (``get_corpus_memory``). A corpus-scoped endpoint also
sends the shared memory with the handshake (``instructions_with_memory``).

The handshake never carries personal notes. It would load them into every session
next to text that other people wrote, on a server that can also post messages.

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
    MCP_INSTRUCTIONS_MAX_CHARS,
    MCP_MEMORY_CUT_NOTICE,
    MCP_PERSONAL_MEMORY_ABOUT,
    MCP_SCOPED_INSTRUCTIONS,
    MCP_SHARED_MEMORY_ABOUT,
)
from opencontractserver.llms.context_guardrails import estimate_token_count
from opencontractserver.shared.services import BaseService

if TYPE_CHECKING:
    from opencontractserver.corpuses.models import Corpus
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
    user = user or AnonymousUser()
    corpus = _find_corpus(corpus_slug, user)
    shared = personal = None
    if corpus.memory_enabled:
        shared = CorpusMemoryService.get_memory(user, corpus.pk, personal=False)
        personal = CorpusMemoryService.get_memory(user, corpus.pk, personal=True)
    return {
        "corpus_slug": corpus_slug,
        "memory_enabled": corpus.memory_enabled,
        "shared_memory": shared
        and {"about": MCP_SHARED_MEMORY_ABOUT, "content": shared.content},
        "personal_memory": personal
        and {"about": MCP_PERSONAL_MEMORY_ABOUT, "content": personal.content},
    }


def instructions_with_memory(
    corpus_slug: str, user: UserOrAnonymous | None = None
) -> str:
    """The scoped server's instructions, with the shared memory if there is any.

    At most ``MCP_INSTRUCTIONS_MAX_CHARS`` long.
    """
    user = user or AnonymousUser()
    corpus = _find_corpus(corpus_slug, user)
    if not corpus.memory_enabled:
        return MCP_SCOPED_INSTRUCTIONS
    shared = CorpusMemoryService.get_memory(user, corpus.pk, personal=False)
    if not shared or not shared.content:
        return MCP_SCOPED_INSTRUCTIONS

    text = _with_quoted_memory(shared.content, shared.content)
    # The budget is in estimated tokens and leaves out the quote marks, so it is
    # lowered until the finished text fits.
    budget = estimate_token_count(shared.content)
    while len(text) > MCP_INSTRUCTIONS_MAX_CHARS and budget > 0:
        budget = min(budget - 1, budget * MCP_INSTRUCTIONS_MAX_CHARS // len(text))
        shown = fit_memory_for_injection(shared.content, max_tokens=budget)
        text = _with_quoted_memory(shown, shared.content)
    return text


def _find_corpus(corpus_slug: str, user: UserOrAnonymous) -> Corpus:
    """The one corpus with this slug that ``user`` can see.

    A slug is unique per creator only. ``get`` raises when the caller can see
    several corpuses with this one, so a memory is never taken from a guess.
    """
    from opencontractserver.corpuses.models import Corpus

    return BaseService.filter_visible(Corpus, user).get(slug=corpus_slug)


def _with_quoted_memory(shown: str, whole: str) -> str:
    """The scoped instructions, then ``shown`` with every line marked as quoted.

    Clients put instructions in the system prompt, and shared memory is written
    by other people. Quoting each line keeps it from passing for a heading or for
    this server's words. That it was cut is said first, because a client may cut
    the end off again.
    """
    about = MCP_SHARED_MEMORY_ABOUT
    if shown != whole:
        about = f"{MCP_MEMORY_CUT_NOTICE} {about}"
    quoted = textwrap.indent(shown, "> ", lambda _: True)
    return f"{MCP_SCOPED_INSTRUCTIONS}\n\n## Shared memory\n{about}\n\n{quoted}"

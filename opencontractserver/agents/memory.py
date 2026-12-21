"""
Agent memory system. A corpus has two kinds of memory.

* **Shared memory** is a first-class markdown Document in the corpus, visible
  and editable by users. Only someone with write access to the corpus adds to
  it, and only on purpose (``asuggest_memory_update``). Every agent on the
  corpus receives it.
* **Personal memory** is one private row per user per corpus
  (``CorpusUserMemory``). It is distilled from chats only that user wrote in,
  and it reaches only the agent in that user's own private chat
  (``llms/agents/agent_factory.py::_may_receive_personal_memory``). Agents
  whose output other people read never receive it.

Nothing here writes a user's chat into shared memory. The functions below
take ``owner_id``: ``None`` means the shared memory, a user id means that
user's personal memory.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, cast

from channels.db import database_sync_to_async
from django.core.files.base import ContentFile

from opencontractserver.constants.agent_memory import (
    MEMORY_DOCUMENT_FILENAME,
    MEMORY_DOCUMENT_TITLE,
    MEMORY_EMPTY_COLLECTION_PLACEHOLDER,
    MEMORY_EMPTY_QUERY_PLACEHOLDER,
    MEMORY_FULL_INJECTION_MAX_TOKENS,
    MEMORY_INJECTION_PREFIX,
    MEMORY_INSIGHT_MAX_LENGTH,
    MEMORY_KEYWORD_SEARCH_TOP_K,
    MEMORY_SECTION_COLLECTION_PATTERNS,
    MEMORY_SECTION_QUERY_PATTERNS,
    PERSONAL_MEMORY_INJECTION_PREFIX,
)
from opencontractserver.constants.document_processing import MARKDOWN_MIME_TYPE
from opencontractserver.llms.context_guardrails import estimate_token_count
from opencontractserver.utils.files import read_field_file_text

if TYPE_CHECKING:
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Memory document template
# ---------------------------------------------------------------------------

_EMPTY_MEMORY_TEMPLATE = """\
---
version: "1.0"
corpus_id: {corpus_id}
last_curated: null
curation_count: 0
---

## {collection_section}

{collection_placeholder}

## {query_section}

{query_placeholder}
"""


def _build_empty_memory(corpus_id: int) -> str:
    """Return the initial content for a new memory document."""
    return _EMPTY_MEMORY_TEMPLATE.format(
        corpus_id=corpus_id,
        collection_section=MEMORY_SECTION_COLLECTION_PATTERNS,
        query_section=MEMORY_SECTION_QUERY_PATTERNS,
        collection_placeholder=MEMORY_EMPTY_COLLECTION_PLACEHOLDER,
        query_placeholder=MEMORY_EMPTY_QUERY_PLACEHOLDER,
    )


# ---------------------------------------------------------------------------
# CRUD operations
# ---------------------------------------------------------------------------


async def get_or_create_memory_document(corpus: Corpus, user: Any) -> Document:
    """Get the existing memory document or create a new empty one.

    If the corpus already has a valid ``memory_document``, return it.
    Otherwise, create a new markdown Document via the corpus's import
    pipeline and link it back to ``corpus.memory_document``.

    Uses ``select_for_update`` to prevent concurrent callers from both
    creating a memory document (which would leave an orphan).

    Args:
        corpus: The Corpus to get/create memory for.
        user: The user whose action creates the document. The import is
            recorded against them; the document itself belongs to the
            corpus owner.

    Returns:
        The memory Document instance.
    """
    from django.db import IntegrityError, transaction

    from opencontractserver.corpuses.models import Corpus as CorpusModel
    from opencontractserver.documents.models import Document as DocumentModel

    def _get_or_create_sync() -> Document:
        # Phase 1: Check under lock whether a memory document already exists.
        with transaction.atomic():
            locked = CorpusModel.objects.select_for_update().get(pk=corpus.pk)

            if locked.memory_document_id:
                try:
                    doc = locked.memory_document
                    if doc is not None:
                        return doc
                except Exception:
                    logger.warning(
                        "memory_document FK on corpus %s is stale, recreating",
                        corpus.id,
                        exc_info=True,
                    )
            # No existing document — fall through to create one.

        # Phase 2: Create the document OUTSIDE the lock so that
        # import_content (potentially slow I/O) does not hold the
        # select_for_update row lock and serialise all requests.
        content = _build_empty_memory(corpus.id).encode("utf-8")
        try:
            # The import is recorded against the person who caused it: the
            # path history names them and the corpus actions it triggers run
            # as them.
            doc, _status, _path = corpus.import_content(
                content=content,
                user=user,
                filename=MEMORY_DOCUMENT_FILENAME,
                file_type=MARKDOWN_MIME_TYPE,
                title=MEMORY_DOCUMENT_TITLE,
                description="Accumulated agent insights for this corpus.",
            )
        except IntegrityError:
            # Another transaction created it concurrently; re-read
            corpus.refresh_from_db()
            if corpus.memory_document_id:
                # FK descriptor raises Document.DoesNotExist if the row is
                # missing — it never returns None when memory_document_id is
                # set. The cast just narrows for mypy.
                return cast(Document, corpus.memory_document)
            raise

        # Phase 3: Re-acquire the lock to write back the FK.
        with transaction.atomic():
            locked = CorpusModel.objects.select_for_update().get(pk=corpus.pk)

            # Another caller may have won the race and already linked a doc.
            if locked.memory_document_id:
                # Our doc is an orphan; delete it and return the winner.
                doc.delete()
                return locked.memory_document

            # Shared memory belongs to the corpus, so the corpus owner owns
            # the document whoever happened to trigger its creation.
            if doc.creator_id != locked.creator_id:
                DocumentModel.objects.filter(pk=doc.pk).update(
                    creator_id=locked.creator_id
                )
                doc.creator_id = locked.creator_id

            locked.memory_document = doc
            locked.save(update_fields=["memory_document"])

        # Keep the in-memory corpus in sync
        corpus.memory_document = doc
        corpus.memory_document_id = doc.pk

        logger.info("Created memory document %s for corpus %s", doc.id, corpus.id)
        return doc

    return await database_sync_to_async(_get_or_create_sync)()


async def read_memory_content(corpus: Corpus, owner_id: Any = None) -> str:
    """Read a memory as text: shared, or ``owner_id``'s personal one.

    Returns empty string if that memory does not exist or has no content.
    """
    if owner_id is not None:
        return await database_sync_to_async(_read_personal)(corpus.id, owner_id)
    if not corpus.memory_document_id:
        return ""

    def _read() -> str:
        doc = corpus.memory_document
        if doc is None or not doc.txt_extract_file:
            return ""
        try:
            return read_field_file_text(doc.txt_extract_file, errors="ignore")
        except Exception:
            logger.warning(
                "Failed to read memory document for corpus %s",
                corpus.id,
            )
            return ""

    return await database_sync_to_async(_read)()


def _read_personal(corpus_id: Any, owner_id: Any) -> str:
    from opencontractserver.agents.models import CorpusUserMemory

    row = CorpusUserMemory.objects.filter(corpus_id=corpus_id, user_id=owner_id)
    return row.values_list("content", flat=True).first() or ""


def _write_personal(corpus_id: Any, owner_id: Any, content: str) -> None:
    from opencontractserver.agents.models import CorpusUserMemory

    CorpusUserMemory.objects.update_or_create(
        corpus_id=corpus_id, user_id=owner_id, defaults={"content": content}
    )


async def update_memory_content(
    corpus: Corpus, new_content: str, user: Any, owner_id: Any = None
) -> Document | None:
    """Replace a memory's content: shared, or ``owner_id``'s personal one.

    A personal memory is a private row, so nothing is returned for it. The
    rest of this describes the shared memory document.

    Creates the memory document if it doesn't exist.  Overwrites the
    ``txt_extract_file`` field and updates the frontmatter timestamp.

    Uses ``select_for_update`` on the document row so that concurrent
    curation tasks targeting the same corpus are serialised at write
    time (the second writer will block until the first commits).

    Reprocessing safety: Memory documents use ``MARKDOWN_MIME_TYPE``,
    which is short-circuited by ``process_doc_on_create_atomic`` (the
    post-save signal marks them COMPLETED immediately without running
    the parser/embedder pipeline).  This means curated content in
    ``txt_extract_file`` is never overwritten by background tasks.

    Args:
        corpus: The Corpus whose memory to update.
        new_content: The full new markdown content.
        user: The user performing the update.

    Returns:
        The updated Document instance.
    """
    from opencontractserver.documents.models import Document as DocumentModel

    if owner_id is not None:
        await database_sync_to_async(_write_personal)(corpus.id, owner_id, new_content)
        return None

    doc = await get_or_create_memory_document(corpus, user)

    def _update() -> Document:
        from django.db import transaction

        with transaction.atomic():
            # Lock the document row to serialise concurrent writers.
            # We must fetch the instance (not just call .exists()) so the
            # row-level lock is held for the duration of the transaction.
            locked_doc = (
                DocumentModel.objects.select_for_update().filter(pk=doc.pk).first()
            )
            if locked_doc is None:
                raise DocumentModel.DoesNotExist(
                    f"Memory document {doc.pk} was deleted concurrently."
                )
            # Free the old storage file when it's safe to do so. The
            # primitive returns False (without deleting) when the blob is
            # shared with a sibling Document (e.g. a corpus-isolated copy
            # created via Corpus.add_document) — see issue #1464.
            locked_doc.safe_delete_field_blob("txt_extract_file")
            locked_doc.txt_extract_file.save(
                MEMORY_DOCUMENT_FILENAME,
                ContentFile(new_content.encode("utf-8")),
                save=True,
            )
        return doc

    await database_sync_to_async(_update)()
    logger.info("Updated memory document %s for corpus %s", doc.id, corpus.id)
    return doc


# ---------------------------------------------------------------------------
# Memory retrieval for injection
# ---------------------------------------------------------------------------


def split_memory_sections(content: str) -> list[str]:
    """Split memory document into sections by ``## `` headers.

    Returns a list of section strings, each starting with its header line.
    The YAML frontmatter (delimited by ``---``) is excluded.

    Note: if the content contains no ``## `` headers the entire body is
    returned as a single-element list.  Callers therefore cannot
    distinguish "one real section" from "headerless free-form content".
    """
    # Strip YAML frontmatter
    stripped = re.sub(r"^---\s*\n.*?\n---\s*\n", "", content, count=1, flags=re.DOTALL)
    # Split on ## headers, keeping the header with its content
    parts = re.split(r"(?=^## )", stripped.strip(), flags=re.MULTILINE)
    return [p.strip() for p in parts if p.strip()]


async def get_memory_for_injection(
    corpus: Corpus, query: str = "", owner_id: Any = None
) -> str:
    """Get memory content formatted for agent system prompt injection.

    ``owner_id`` selects that user's personal memory instead of the shared one.

    Uses a hybrid strategy:
    - If the memory document is small (< ``MEMORY_FULL_INJECTION_MAX_TOKENS``
      estimated tokens), return the full content.
    - If larger, return only the sections most relevant to ``query`` using
      simple keyword overlap scoring (no embedding call needed for this
      lightweight first pass).

    Args:
        corpus: The Corpus to retrieve memory for.
        query: Optional relevance signal (e.g., the user's message or system prompt).

    Returns:
        Formatted memory string ready for injection, or empty string if
        no memory exists or memory is empty.
    """
    content = await read_memory_content(corpus, owner_id)
    if not content:
        return ""

    # Strip frontmatter for token estimation
    body = re.sub(
        r"^---\s*\n.*?\n---\s*\n", "", content, count=1, flags=re.DOTALL
    ).strip()
    if not body:
        return ""

    # Check for placeholder-only content
    if (
        MEMORY_EMPTY_COLLECTION_PLACEHOLDER in body
        and MEMORY_EMPTY_QUERY_PLACEHOLDER in body
    ):
        return ""

    token_count = estimate_token_count(body)

    if token_count > MEMORY_FULL_INJECTION_MAX_TOKENS:
        logger.warning(
            "Memory document for corpus %s exceeds full-injection threshold "
            "(%d tokens > %d max); falling back to section filtering",
            corpus.id,
            token_count,
            MEMORY_FULL_INJECTION_MAX_TOKENS,
        )

    if token_count <= MEMORY_FULL_INJECTION_MAX_TOKENS:
        # Full injection — include everything
        return body

    # Keyword-overlap fallback: score sections by word overlap with query
    sections = split_memory_sections(content)
    if not sections:
        return ""

    if query:
        # Score by word overlap and keep the most relevant sections
        query_words = set(query.lower().split())
        scored = []
        for section in sections:
            section_words = set(section.lower().split())
            overlap = len(query_words & section_words)
            scored.append((overlap, section))

        scored.sort(key=lambda x: x[0], reverse=True)
        sections = [s for _, s in scored[:MEMORY_KEYWORD_SEARCH_TOP_K] if s]

    return _fit_sections_to_budget(sections, MEMORY_FULL_INJECTION_MAX_TOKENS)


def _fit_sections_to_budget(sections: list[str], budget: int) -> str:
    """Join whole sections, in order, until the token budget is spent.

    A first section that is over budget on its own is trimmed to its newest
    lines, so a memory made of one long section is still bounded.
    """
    parts: list[str] = []
    for section in sections:
        cost = estimate_token_count(section)
        if cost > budget:
            if not parts:
                parts.append(_trim_section_to_budget(section, budget))
            break
        parts.append(section)
        budget -= cost
    return "\n\n".join(part for part in parts if part)


def _trim_section_to_budget(section: str, budget: int) -> str:
    """Keep a section's header and as many of its newest lines as fit.

    Insights are appended, so the newest are last. The newest line is kept
    even when it alone is over budget: lines a curation run writes are capped
    at ``MEMORY_INSIGHT_MAX_LENGTH``, and a longer one was written by hand.
    """
    header, _, body = section.partition("\n")
    kept: list[str] = []
    for line in reversed([ln for ln in body.split("\n") if ln.strip()]):
        cost = estimate_token_count(line)
        if kept and cost > budget:
            break
        kept.append(line)
        budget -= cost
    return "\n".join([header, "", *reversed(kept)])


def format_memory_for_prompt(memory_content: str, personal: bool = False) -> str:
    """Wrap memory content with the standard injection prefix.

    Args:
        memory_content: Raw memory content (already filtered/trimmed).
        personal: Whether this is the reading user's own memory.

    Returns:
        The formatted block ready to append to a system prompt.
    """
    if not memory_content:
        return ""
    prefix = PERSONAL_MEMORY_INJECTION_PREFIX if personal else MEMORY_INJECTION_PREFIX
    return f"{prefix}{memory_content}\n"


# ---------------------------------------------------------------------------
# Curation helpers
# ---------------------------------------------------------------------------

_CURATION_SYSTEM_PROMPT = """\
You are a memory curator for a document analysis system. Your job is to review \
a completed conversation between a user and an AI agent about a document corpus, \
and extract GENERALIZABLE insights that would help future interactions.

RULES:
1. Extract PATTERNS, not specifics. Say "Users often ask about X" NOT "User John asked about X".
2. NEVER include personal information, specific user queries, or conversation details.
3. Focus on: document structure patterns, effective search strategies, common topics, \
domain-specific knowledge discovered during the conversation.
4. DEDUPLICATE: if an insight is already in the existing memory, skip it or refine it.
5. Be concise: each insight should be 1-2 sentences with a bold title prefix.
6. Maximum {max_insights} new insights per curation run.

Format each insight as: - **Title**: Description"""

_CURATION_USER_PROMPT = """\
EXISTING MEMORY:
{current_memory}

CONVERSATION TO REFLECT ON:
{conversation}

Based on the conversation above, output ONLY a JSON object (no markdown fences) with:
{{
  "collection_patterns": ["- **Title**: insight", ...],
  "query_patterns": ["- **Title**: insight", ...],
  "refinements": [
    {{"existing": "- **Title**: the old insight", "refined": "- **Title**: the improved insight"}},
    ...
  ]
}}

A refinement replaces one whole line. "existing" must be an insight line \
copied exactly from EXISTING MEMORY; anything else is ignored.

If there are no new insights to add, return empty lists. Be selective — only \
add truly useful, generalizable patterns."""


def build_curation_prompt(
    current_memory: str,
    conversation_text: str,
    max_insights: int,
) -> tuple[str, str]:
    """Build the system and user prompts for memory curation.

    Args:
        current_memory: Current memory document content.
        conversation_text: The conversation to reflect on.
        max_insights: Maximum new insights to extract.

    Returns:
        Tuple of (system_prompt, user_prompt).
    """
    system = _CURATION_SYSTEM_PROMPT.format(max_insights=max_insights)
    user = _CURATION_USER_PROMPT.format(
        current_memory=current_memory or "(empty -- no existing memory)",
        conversation=conversation_text,
    )
    return system, user


@dataclass(frozen=True)
class CurationPlan:
    """A curation proposal, reduced to the changes the code allows.

    The proposal comes from a model that has read a conversation, so nothing
    in it is trusted: ``plan_curation`` keeps only single-line insights of
    bounded length and whole-line replacements of insights that exist.
    """

    collection_patterns: list[str]
    query_patterns: list[str]
    # (existing insight line, the line that replaces it)
    refinements: list[tuple[str, str]]


def plan_curation(
    current_content: str,
    collection_patterns: Any,
    query_patterns: Any,
    refinements: Any,
    *,
    max_new_insights: int | None = None,
) -> CurationPlan:
    """Reduce a raw curation proposal to what may be applied to a memory.

    * A new insight becomes one list-item line of at most
      ``MEMORY_INSIGHT_MAX_LENGTH`` characters. It can never be a heading or
      frontmatter. Insights the memory already holds are dropped, and at most
      ``max_new_insights`` are kept across both sections.
    * A refinement is kept only when its ``existing`` text is a whole insight
      line of the memory. It cannot touch a heading, frontmatter or part of a
      line.

    Anything that is not the expected shape (a missing list, a non-string
    insight, a refinement that is not an object) is ignored.
    """
    known = {line.rstrip() for line in current_content.split("\n")}

    kept_refinements: list[tuple[str, str]] = []
    for ref in _as_list(refinements):
        if not isinstance(ref, dict):
            continue
        old = _as_existing_line(ref.get("existing"))
        new = _as_insight(ref.get("refined"))
        if old and new and old in known:
            kept_refinements.append((old, new))
            known.discard(old)
            known.add(new)

    remaining = max_new_insights

    def _new_insights(patterns: Any) -> list[str]:
        nonlocal remaining
        kept: list[str] = []
        for pattern in _as_list(patterns):
            if remaining is not None and remaining <= 0:
                break
            insight = _as_insight(pattern)
            if not insight or insight in known:
                continue
            known.add(insight)
            kept.append(insight)
            if remaining is not None:
                remaining -= 1
        return kept

    return CurationPlan(
        collection_patterns=_new_insights(collection_patterns),
        query_patterns=_new_insights(query_patterns),
        refinements=kept_refinements,
    )


def apply_curation(
    current_content: str,
    plan: CurationPlan,
    *,
    max_section_insights: int | None = None,
) -> str:
    """Apply a ``CurationPlan`` to a memory and return the new content.

    Updates the frontmatter ``last_curated`` and ``curation_count`` when the
    memory has them.

    Args:
        current_content: The current memory markdown.
        plan: The changes to make, from ``plan_curation``.
        max_section_insights: When set, each section keeps at most this many
            insights and the oldest are dropped. Used for personal memory,
            which grows with every chat. Shared memory is not pruned.

    Returns:
        The updated memory content.
    """
    lines = current_content.split("\n")
    for old, new in plan.refinements:
        for index, line in enumerate(lines):
            if line.rstrip() == old:
                lines[index] = new
                break
    result = "\n".join(lines)

    for section, placeholder, patterns in (
        (
            MEMORY_SECTION_COLLECTION_PATTERNS,
            MEMORY_EMPTY_COLLECTION_PLACEHOLDER,
            plan.collection_patterns,
        ),
        (
            MEMORY_SECTION_QUERY_PATTERNS,
            MEMORY_EMPTY_QUERY_PLACEHOLDER,
            plan.query_patterns,
        ),
    ):
        marker = f"## {section}"
        if patterns:
            # A memory with no such section yet (a new personal memory, or a
            # document someone emptied) gets it, so insights are never
            # silently dropped.
            if _find_section_header(result, marker) is None:
                result = f"{result.rstrip()}\n\n{marker}\n".lstrip("\n")
            result = result.replace(f"{marker}\n\n{placeholder}", marker)
            section_end = _find_section_end(result, marker)
            insert_text = "\n" + "\n".join(patterns) + "\n"
            result = result[:section_end] + insert_text + result[section_end:]
        if max_section_insights is not None:
            result = _keep_newest_insights(result, marker, max_section_insights)

    # Update frontmatter timestamps
    now_iso = datetime.now(timezone.utc).isoformat()
    result = re.sub(r"last_curated:.*", f'last_curated: "{now_iso}"', result)
    # Increment curation count
    count_match = re.search(r"curation_count:\s*(\d+)", result)
    if count_match:
        old_count = int(count_match.group(1))
        result = result.replace(
            count_match.group(0),
            f"curation_count: {old_count + 1}",
        )

    return result


def merge_curation_into_memory(
    current_content: str,
    collection_patterns: list[str],
    query_patterns: list[str],
    refinements: list[dict[str, Any]],
) -> str:
    """Merge curation results into an existing memory.

    Appends new insights to the appropriate sections and applies refinements
    to existing entries, within the bounds ``plan_curation`` enforces.

    Args:
        current_content: The current memory markdown.
        collection_patterns: New collection pattern entries to append.
        query_patterns: New query pattern entries to append.
        refinements: List of dicts with ``existing`` and ``refined`` keys.

    Returns:
        The updated memory content.
    """
    if not collection_patterns and not query_patterns and not refinements:
        return current_content

    plan = plan_curation(
        current_content, collection_patterns, query_patterns, refinements
    )
    return apply_curation(current_content, plan)


def _as_list(value: Any) -> list[Any]:
    """A proposal field is a list. Anything else proposes nothing."""
    return value if isinstance(value, list) else []


def _as_insight(text: Any) -> str:
    """One insight: a single list-item line of bounded length, or ``""``.

    Line breaks are folded into spaces and the line always starts with
    ``- ``, so proposed text can never become a heading or frontmatter.
    """
    if not isinstance(text, str):
        return ""
    line = " ".join(text.split())
    if not line.startswith("- "):
        line = f"- {line}"
    line = line[:MEMORY_INSIGHT_MAX_LENGTH].rstrip()
    return line if line[2:].strip() else ""


def _as_existing_line(text: Any) -> str:
    """The insight line a refinement points at, or ``""``.

    The list marker is added when the proposal left it out. The text is not
    otherwise changed, because it has to equal a line of the memory.
    """
    if not isinstance(text, str) or not text.strip():
        return ""
    line = text.strip()
    return line if line.startswith("- ") else f"- {line}"


def _find_section_header(content: str, section_header: str) -> re.Match[str] | None:
    """Find a section header that is a whole line of ``content``.

    The same words inside an insight are not a header.
    """
    return re.search(
        rf"^{re.escape(section_header)}[ \t\r]*$", content, flags=re.MULTILINE
    )


def _find_section_end(content: str, section_header: str) -> int:
    """Find the character position where a section ends.

    A section ends at the next ``## `` header or at end of document.

    Raises:
        ValueError: If *section_header* is not found in *content*.
            Callers must verify the header exists before calling.
    """
    header = _find_section_header(content, section_header)
    if header is None:
        raise ValueError(f"Section header {section_header!r} not found in content")
    # Look for the next ## header after this section's header line
    next_section = content.find("\n## ", header.end())
    if next_section == -1:
        return len(content)
    return next_section


def _keep_newest_insights(content: str, section_header: str, limit: int) -> str:
    """Drop the oldest insights of a section beyond ``limit``.

    Insights are appended, so the oldest are first. Lines that are not
    insights are left alone.
    """
    header = _find_section_header(content, section_header)
    if header is None:
        return content
    section_end = _find_section_end(content, section_header)
    body = content[header.end() : section_end].split("\n")
    insight_lines = [i for i, line in enumerate(body) if line.startswith("- ")]
    dropped = set(insight_lines[: max(len(insight_lines) - limit, 0)])
    if not dropped:
        return content
    kept = "\n".join(line for i, line in enumerate(body) if i not in dropped)
    return content[: header.end()] + kept + content[section_end:]

"""
Agent memory system. A corpus has two kinds of memory.

* **Shared memory** belongs to the corpus. Its text is kept in a markdown
  Document (``Corpus.memory_document``) that is not one of the corpus's
  documents. Only someone with write access to the corpus adds to it, and only
  on purpose (``asuggest_memory_update``). Every agent on the corpus receives
  it.
* **Personal memory** is one private row per user per corpus
  (``CorpusUserMemory``). It is distilled from chats only that user wrote in,
  and it reaches only that user, the agent in their own private chat
  (``llms/agents/agent_factory.py::_may_receive_personal_memory``) and an MCP
  client signed in as them (``mcp/memory.py``). Agents whose output other
  people read never receive it.

Nothing here writes a user's chat into shared memory. The functions below
take ``owner_id``: ``None`` means the shared memory, a user id means that
user's personal memory.

``write_memory`` is the only place a memory changes, and it records every
change as a ``CorpusMemoryRevision``. People read and edit memories through
``agents/services/corpus_memory_service.py``, which holds the access rules.
"""

from __future__ import annotations

import difflib
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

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
from opencontractserver.constants.context_guardrails import CHARS_PER_TOKEN_ESTIMATE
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


# The template's own block and nothing else. People may start their text with a
# ``---`` rule, so any other line between two of them is theirs. Each line can
# match in one way only, which keeps the match linear in the length of the text.
_FRONTMATTER = re.compile(
    r"\A---[ \t\r]*\n"
    r"(?:(?:version|corpus_id|last_curated|curation_count):.*\n)+"
    r"---[ \t\r]*\n"
)
# A section heading with nothing under it but the template's placeholder.
_EMPTY_SECTION = re.compile(
    rf"^## .*\n\s*(?:{re.escape(MEMORY_EMPTY_COLLECTION_PLACEHOLDER)}"
    rf"|{re.escape(MEMORY_EMPTY_QUERY_PLACEHOLDER)})\s*(?=^## |\Z)",
    flags=re.MULTILINE,
)


def split_frontmatter(content: str) -> tuple[str, str]:
    """Split a memory into its YAML frontmatter (or ``""``) and the rest."""
    match = _FRONTMATTER.match(content)
    end = match.end() if match else 0
    return content[:end], content[end:]


def memory_text(content: str) -> str:
    """What a memory says, without its frontmatter and its empty sections.

    ``apply_curation`` adds a section back when it has something to put there.
    """
    return _EMPTY_SECTION.sub("", split_frontmatter(content)[1]).strip()


# ---------------------------------------------------------------------------
# CRUD operations
# ---------------------------------------------------------------------------


async def get_or_create_memory_document(corpus: Corpus, user: Any) -> Document:
    """Async form of ``_get_or_create_document``."""
    return await database_sync_to_async(_get_or_create_document)(corpus, user)


def _get_or_create_document(corpus: Corpus, user: Any) -> Document:
    """Get the existing memory document or create a new empty one.

    The document only stores the text. It is never filed into the corpus (it
    has no ``DocumentPath``), so nothing that lists, counts, copies or
    searches a corpus's documents meets it. People find it in the Memory tab.

    Args:
        corpus: The Corpus to get/create memory for.
        user: The user whose action creates the document. Only logged: the
            document belongs to the corpus owner, whoever caused it.

    Returns:
        The memory Document instance.
    """
    from django.db import transaction

    from opencontractserver.corpuses.models import Corpus as CorpusModel
    from opencontractserver.documents.models import Document as DocumentModel

    # The lock keeps two callers from each creating a document.
    with transaction.atomic():
        locked = CorpusModel.objects.select_for_update().get(pk=corpus.pk)
        doc = locked.memory_document
        if doc is None:
            doc = DocumentModel.objects.create(
                title=MEMORY_DOCUMENT_TITLE,
                description="Accumulated agent insights for this corpus.",
                file_type=MARKDOWN_MIME_TYPE,
                txt_extract_file=ContentFile(
                    _build_empty_memory(corpus.pk).encode("utf-8"),
                    name=MEMORY_DOCUMENT_FILENAME,
                ),
                creator_id=locked.creator_id,
            )
            locked.memory_document = doc
            locked.save(update_fields=["memory_document"])
            logger.info(
                "User %s created memory document %s for corpus %s",
                user.pk,
                doc.pk,
                corpus.pk,
            )

    # Keep the in-memory corpus in sync
    corpus.memory_document = doc
    return doc


class MemoryUnreadable(Exception):
    """Storage failed to return a memory. Shown to people, so it says no more."""

    def __init__(self) -> None:
        super().__init__("This memory could not be read. Try again later.")


async def read_memory_content(corpus: Corpus, owner_id: Any = None) -> str:
    """Async form of ``read_memory``."""
    return await database_sync_to_async(read_memory)(corpus, owner_id)


def read_memory(corpus: Corpus, owner_id: Any = None, *, strict: bool = False) -> str:
    """Read a memory as text: shared, or ``owner_id``'s personal one.

    Returns empty string if that memory does not exist or has no content. An
    agent works without a memory that storage fails to return, so that counts
    as empty too, unless ``strict``: a person must not be shown an empty memory
    to edit while the real one still exists.

    Raises:
        MemoryUnreadable: ``strict``, and storage failed.
    """
    if owner_id is not None:
        from opencontractserver.agents.models import CorpusUserMemory

        row = CorpusUserMemory.objects.filter(corpus_id=corpus.id, user_id=owner_id)
        return row.values_list("content", flat=True).first() or ""

    if not corpus.memory_document_id or corpus.memory_document is None:
        return ""
    try:
        return _read_document(corpus.memory_document)
    except Exception as exc:
        logger.warning("Failed to read memory document for corpus %s", corpus.id)
        if strict:
            raise MemoryUnreadable from exc
        return ""


def _read_document(doc: Document) -> str:
    if not doc.txt_extract_file:
        return ""
    try:
        return read_field_file_text(doc.txt_extract_file, errors="ignore")
    except FileNotFoundError:
        # Each write stores a new file and deletes the one before it, so a
        # ``doc`` loaded earlier can name a file that is gone.
        missing = doc.txt_extract_file.name
        doc.refresh_from_db(fields=["txt_extract_file"])
        if doc.txt_extract_file.name != missing:
            return _read_document(doc)
        # The text is lost. Counting it as empty lets people write a new one.
        logger.error("Memory file %s is missing from storage", missing)
        return ""


async def update_memory_content(
    corpus: Corpus,
    new_content: str | Callable[[str], str],
    user: Any,
    owner_id: Any = None,
    *,
    by_agent: bool = False,
) -> Document | None:
    """Async form of ``write_memory``."""
    return await database_sync_to_async(write_memory)(
        corpus, new_content, user, owner_id, by_agent=by_agent
    )


def write_memory(
    corpus: Corpus,
    new_content: str | Callable[[str], str],
    user: Any,
    owner_id: Any = None,
    *,
    by_agent: bool = False,
) -> Document | None:
    """Change a memory and record the change: shared, or ``owner_id``'s own.

    This is the only place a memory changes. The memory is read, changed,
    recorded and saved under one row lock, so two writers cannot undo each
    other. A writer whose new text depends on the old (curation, an added
    insight, a check that nothing changed since) passes a function, which
    receives the text as it stands under that lock and may raise to abandon
    the write.

    A personal memory is a private row, so nothing is returned for it. The
    shared memory document is created if it does not exist.

    Reprocessing safety: Memory documents use ``MARKDOWN_MIME_TYPE``,
    which is short-circuited by ``process_doc_on_create_atomic`` (the
    post-save signal marks them COMPLETED immediately without running
    the parser/embedder pipeline).  This means curated content in
    ``txt_extract_file`` is never overwritten by background tasks.

    Args:
        corpus: The Corpus whose memory to update.
        new_content: The full new markdown, or a function from the current
            markdown to the new.
        user: The person the change is recorded against.
        owner_id: Whose personal memory to change. ``None`` for shared memory.
        by_agent: Whether an agent wrote the change on ``user``'s behalf.

    Returns:
        The updated shared memory Document, or None for a personal memory.
    """
    from django.db import transaction

    from opencontractserver.agents.models import CorpusMemoryRevision, CorpusUserMemory
    from opencontractserver.documents.models import Document as DocumentModel

    doc = _get_or_create_document(corpus, user) if owner_id is None else None

    with transaction.atomic():
        personal: CorpusUserMemory | None = None
        locked_doc: Document | None = None
        if doc is None:
            personal, _ = CorpusUserMemory.objects.select_for_update().get_or_create(
                corpus_id=corpus.id, user_id=owner_id
            )
            current = personal.content
        else:
            locked_doc = (
                DocumentModel.objects.select_for_update().filter(pk=doc.pk).first()
            )
            if locked_doc is None:
                raise DocumentModel.DoesNotExist(
                    f"Memory document {doc.pk} was deleted concurrently."
                )
            # Unlike ``read_memory`` this raises when storage fails. Reading a
            # failure as an empty memory would replace the real one.
            current = _read_document(locked_doc)

        content = new_content(current) if callable(new_content) else new_content

        before, after = memory_text(current), memory_text(content)
        if before != after:
            CorpusMemoryRevision.objects.create(
                corpus_id=corpus.id,
                personal_memory=personal,
                author=user,
                by_agent=by_agent,
                diff=diff_memory(before, after),
            )

        if personal is not None:
            personal.content = content
            personal.save(update_fields=["content", "modified"])
        elif locked_doc is not None:
            # The old file is all there is if this write fails or is rolled
            # back, so it is freed only once the new one is committed.
            replaced = DocumentModel(
                pk=locked_doc.pk, txt_extract_file=locked_doc.txt_extract_file.name
            )
            locked_doc.txt_extract_file.save(
                MEMORY_DOCUMENT_FILENAME,
                ContentFile(content.encode("utf-8")),
                save=True,
            )
            # Keeps a file that a sibling Document shares (e.g. a
            # corpus-isolated copy created via Corpus.add_document) — see
            # issue #1464.
            transaction.on_commit(
                lambda: replaced.safe_delete_field_blob("txt_extract_file"),
                robust=True,
            )
            corpus.memory_document = doc = locked_doc

    logger.info(
        "Updated %s memory of corpus %s",
        "shared" if owner_id is None else "personal",
        corpus.id,
    )
    return doc


def diff_memory(before: str, after: str) -> str:
    """Every line removed and added, as a unified diff without context.

    The two leading file-name lines are left out, so the first character of a
    line always says what the line is (``-``, ``+`` or ``@``).
    """
    lines = difflib.unified_diff(
        before.split("\n") if before else [],
        after.split("\n") if after else [],
        lineterm="",
        n=0,
    )
    return "\n".join(list(lines)[2:])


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
    stripped = split_frontmatter(content)[1]
    # Split on ## headers, keeping the header with its content
    parts = re.split(r"(?=^## )", stripped.strip(), flags=re.MULTILINE)
    return [p.strip() for p in parts if p.strip()]


async def get_memory_for_injection(
    corpus: Corpus, query: str = "", owner_id: Any = None, reader_id: Any = None
) -> str:
    """Get memory content formatted for agent system prompt injection.

    ``owner_id`` selects that user's personal memory instead of the shared one.
    ``reader_id`` is whom the agent works for, who has to be able to read the shared one.
    ``None`` is a visitor.

    Args:
        corpus: The Corpus to retrieve memory for.
        query: Optional relevance signal (e.g., the user's message or system prompt).

    Returns:
        What ``fit_memory_for_injection`` keeps of the memory, or empty string
        if no memory exists or memory is empty.
    """
    if owner_id is None:
        from opencontractserver.agents.services import CorpusMemoryService

        may_read = database_sync_to_async(CorpusMemoryService.can_read_shared)
        if not await may_read(reader_id, corpus):
            return ""
    body = memory_text(await read_memory_content(corpus, owner_id))
    fitted = fit_memory_for_injection(body, query)
    if fitted != body:
        logger.warning(
            "Memory document for corpus %s exceeds full-injection threshold "
            "(%d tokens); injecting only part of it",
            corpus.id,
            MEMORY_FULL_INJECTION_MAX_TOKENS,
        )
    return fitted


def fit_memory_for_injection(
    body: str, query: str = "", max_tokens: int = MEMORY_FULL_INJECTION_MAX_TOKENS
) -> str:
    """As much of a memory as may be put in front of an agent unasked.

    A memory of at most ``max_tokens`` estimated tokens is returned whole. Of a
    larger one, the sections most relevant to ``query`` are kept, scored by
    simple keyword overlap (no embedding call is needed for this lightweight
    first pass), as far as the same budget allows.
    """
    if estimate_token_count(body) <= max_tokens:
        return body

    sections = split_memory_sections(body)
    if query:
        # Score by word overlap and keep the most relevant sections
        query_words = set(query.lower().split())
        scored = []
        for section in sections:
            section_words = set(section.lower().split())
            overlap = len(query_words & section_words)
            scored.append((overlap, section))

        scored.sort(key=lambda x: x[0], reverse=True)
        sections = [s for _, s in scored[:MEMORY_KEYWORD_SEARCH_TOP_K]]

    return _fit_sections_to_budget(sections, max_tokens)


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

    Insights are appended, so the newest are last. The header, and the newest
    line when it alone is over budget, are cut to what fits: people may write
    lines of any length.
    """
    header, _, body = section.partition("\n")
    if not header.startswith("## "):
        header, body = "", section
    header = _cut_to_budget(header, budget)
    budget -= estimate_token_count(header)
    kept: list[str] = []
    for line in reversed([ln for ln in body.split("\n") if ln.strip()]):
        cost = estimate_token_count(line)
        if cost > budget:
            if not kept:
                kept.append(_cut_to_budget(line, budget))
            break
        kept.append(line)
        budget -= cost
    return "\n".join([header, "", *reversed(kept)]).strip()


def _cut_to_budget(line: str, budget: int) -> str:
    return line[: int(max(budget, 0) * CHARS_PER_TOKEN_ESTIMATE)]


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
        max_section_insights: When set, a section that new insights take past
            this many drops as many of its oldest, but never more than were
            added: a longer list is one its owner wrote. Used for personal
            memory, which grows with every chat. Shared memory is not pruned.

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
                result = _make_room_for_insights(
                    result, marker, len(patterns), max_section_insights
                )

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


def _make_room_for_insights(
    content: str, section_header: str, added: int, limit: int
) -> str:
    """Drop a section's oldest insights beyond ``limit``, at most ``added``.

    Insights are appended, so the oldest are first. Lines that are not
    insights are left alone.
    """
    header = _find_section_header(content, section_header)
    if header is None:
        return content
    section_end = _find_section_end(content, section_header)
    body = content[header.end() : section_end].split("\n")
    insight_lines = [i for i, line in enumerate(body) if line.startswith("- ")]
    excess = min(len(insight_lines) - limit, added)
    dropped = set(insight_lines[: max(excess, 0)])
    if not dropped:
        return content
    kept = "\n".join(line for i, line in enumerate(body) if i not in dropped)
    return content[: header.end()] + kept + content[section_end:]

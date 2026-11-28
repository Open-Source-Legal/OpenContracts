"""Locate extracted values in the document text.

The three-tier aligner (exact → whitespace/case-normalised → fuzzy) and the
groundable-string walker are ported from
``opencontractserver/utils/text_alignment.py`` and
``opencontractserver/utils/extraction_grounding.py::extract_groundable_strings``.
Instead of creating server annotations, matches are reported as character
spans plus the ids of the most specific annotations that contain them.
"""

from __future__ import annotations

import dataclasses
import difflib
import logging
import re
import time
from enum import Enum
from typing import TYPE_CHECKING, Any

from oc_extract.constants import (
    DEFAULT_FUZZY_THRESHOLD,
    FUZZY_ANCHOR_MIN_NGRAM_WORDS,
    FUZZY_PER_QUERY_TIMEOUT_SECONDS,
    FUZZY_STEP_DIVISOR,
    FUZZY_WINDOW_MAX_RATIO,
    FUZZY_WINDOW_MIN_RATIO,
    FUZZY_WINDOW_SIZE_STEPS,
    MAX_DOC_LENGTH_FOR_FUZZY,
    MAX_GROUNDABLE_STRINGS,
    MAX_QUERY_LENGTH_FOR_FUZZY,
    MIN_ALIGNMENT_QUERY_LENGTH,
    MIN_GROUNDABLE_LENGTH,
    NON_GROUNDABLE_LITERALS,
)
from oc_extract.models import GroundedSpan

if TYPE_CHECKING:
    from oc_extract.index import DocumentIndex

logger = logging.getLogger(__name__)

_WHITESPACE_CHARS = frozenset(" \t\n\r\f\v")
_WHITESPACE_RE = re.compile(r"\s+")
_WORD_RE = re.compile(r"\w+")


class MatchType(str, Enum):
    EXACT = "exact"
    NORMALIZED = "normalized"
    FUZZY = "fuzzy"


@dataclasses.dataclass(frozen=True)
class AlignmentResult:
    """``query_text`` found at ``document_text[char_start:char_end]``."""

    query_text: str
    matched_text: str
    char_start: int
    char_end: int
    match_quality: float
    match_type: MatchType


def normalize_text(text: str) -> str:
    """Collapse whitespace runs to one space and lowercase."""
    return _WHITESPACE_RE.sub(" ", text.strip()).lower()


class NormalizedText:
    """A whitespace-collapsed, lowercased view of a text with a position map.

    ``char_map[i]`` is the index in the original text of normalised char ``i``,
    so a hit in the normalised view maps back to original offsets.
    """

    def __init__(self, text: str) -> None:
        self.original = text
        chars: list[str] = []
        char_map: list[int] = []
        in_whitespace = False
        for index, char in enumerate(text):
            if char in _WHITESPACE_CHARS:
                if not in_whitespace and chars:
                    chars.append(" ")
                    char_map.append(index)
                    in_whitespace = True
            else:
                chars.append(char.lower())
                char_map.append(index)
                in_whitespace = False
        self.text = "".join(chars)
        self.char_map = char_map

    def find(self, query: str, start: int = 0) -> tuple[int, int] | None:
        """Original ``(start, end)`` of ``query`` at/after original ``start``."""
        needle = normalize_text(query)
        if not needle:
            return None
        norm_start = self._to_normalized(start)
        position = self.text.find(needle, norm_start)
        if position == -1:
            return None
        norm_end = position + len(needle)
        # The next char_map entry is the exclusive end, so a match that ends
        # on collapsed whitespace is not off by one.
        end = (
            self.char_map[norm_end]
            if norm_end < len(self.char_map)
            else len(self.original)
        )
        return self.char_map[position], end

    def _to_normalized(self, original_index: int) -> int:
        if original_index <= 0:
            return 0
        # char_map is sorted; binary search for the first entry >= index.
        low, high = 0, len(self.char_map)
        while low < high:
            mid = (low + high) // 2
            if self.char_map[mid] < original_index:
                low = mid + 1
            else:
                high = mid
        return low


def _has_anchor_ngram(
    query: str,
    doc_text: str,
    *,
    n: int = FUZZY_ANCHOR_MIN_NGRAM_WORDS,
    doc_lower: str | None = None,
) -> bool:
    """Does ``query`` share ``n`` consecutive words with the document?

    A cheap, case-insensitive pre-filter that skips most hopeless fuzzy
    scans. ``n <= 0`` disables it. ``doc_lower`` lets a caller hoist the
    lowercasing out of a per-query loop.
    """
    if n <= 0:
        return True
    words = _WORD_RE.findall(query.lower())
    if len(words) < n:
        return True
    haystack = doc_text.lower() if doc_lower is None else doc_lower
    return any(
        " ".join(words[i : i + n]) in haystack for i in range(len(words) - n + 1)
    )


def _fuzzy_find(query: str, doc_text: str, threshold: float) -> AlignmentResult | None:
    query_len = len(query)
    if not query_len or not doc_text:
        return None
    min_window = max(1, int(query_len * FUZZY_WINDOW_MIN_RATIO))
    max_window = min(len(doc_text), int(query_len * FUZZY_WINDOW_MAX_RATIO))
    step = max(1, query_len // FUZZY_STEP_DIVISOR)
    deadline = time.monotonic() + FUZZY_PER_QUERY_TIMEOUT_SECONDS

    best_ratio, best_start, best_end = 0.0, -1, -1

    def consider(start: int, end: int) -> None:
        nonlocal best_ratio, best_start, best_end
        ratio = difflib.SequenceMatcher(
            None, query, doc_text[start:end], autojunk=False
        ).ratio()
        if ratio > best_ratio:
            best_ratio, best_start, best_end = ratio, start, end

    size_step = max(1, (max_window - min_window) // FUZZY_WINDOW_SIZE_STEPS)
    timed_out = False
    for window in range(min_window, max_window + 1, size_step):
        for start in range(0, len(doc_text) - window + 1, step):
            if time.monotonic() >= deadline:
                timed_out = True
                break
            consider(start, start + window)
        if timed_out:
            logger.warning(
                "Fuzzy search timed out after %.1fs (query %d chars, best=%.2f)",
                FUZZY_PER_QUERY_TIMEOUT_SECONDS,
                query_len,
                best_ratio,
            )
            break

    if best_ratio < threshold or best_start < 0:
        return None

    # Refine around the best coarse hit, within the same deadline.
    refine_start = max(0, best_start - step)
    refine_limit = min(len(doc_text), best_end + step)
    width = best_end - best_start
    for window in (width - 1, width, width + 1):
        if window < 1:
            continue
        for start in range(
            refine_start, min(refine_limit - window + 1, refine_start + 2 * step)
        ):
            if time.monotonic() >= deadline:
                break
            consider(start, start + window)

    return AlignmentResult(
        query_text=query,
        matched_text=doc_text[best_start:best_end],
        char_start=best_start,
        char_end=best_end,
        match_quality=best_ratio,
        match_type=MatchType.FUZZY,
    )


def align_text_to_document(
    query_texts: list[str],
    document_text: str,
    *,
    fuzzy_threshold: float = DEFAULT_FUZZY_THRESHOLD,
    enable_fuzzy: bool = True,
    min_query_length: int = MIN_ALIGNMENT_QUERY_LENGTH,
    normalized: NormalizedText | None = None,
) -> list[AlignmentResult]:
    """Best location of each query in ``document_text``; misses are omitted.

    Tiers, in order: exact ``str.find``, whitespace/case-normalised find,
    then a bounded fuzzy scan. Queries shorter than ``min_query_length`` are
    skipped. Pass ``normalized`` to reuse one index across calls.
    """
    if not document_text:
        return []
    normalized = normalized or NormalizedText(document_text)
    doc_lower: str | None = None
    results: list[AlignmentResult] = []

    for query in query_texts:
        if not query or len(query) < min_query_length:
            continue

        position = document_text.find(query)
        if position != -1:
            results.append(
                AlignmentResult(
                    query, query, position, position + len(query), 1.0, MatchType.EXACT
                )
            )
            continue

        span = normalized.find(query)
        if span is not None:
            matched = document_text[span[0] : span[1]]
            quality = difflib.SequenceMatcher(
                None, query, matched, autojunk=False
            ).ratio()
            results.append(
                AlignmentResult(
                    query, matched, span[0], span[1], quality, MatchType.NORMALIZED
                )
            )
            continue

        if not enable_fuzzy:
            continue
        if len(document_text) > MAX_DOC_LENGTH_FOR_FUZZY:
            continue
        if len(query) > MAX_QUERY_LENGTH_FOR_FUZZY:
            continue
        if doc_lower is None:
            doc_lower = document_text.lower()
        if not _has_anchor_ngram(query, document_text, doc_lower=doc_lower):
            continue
        fuzzy = _fuzzy_find(query, document_text, fuzzy_threshold)
        if fuzzy is not None:
            results.append(fuzzy)
    return results


def _is_non_groundable(value: str) -> bool:
    if value.lower() in NON_GROUNDABLE_LITERALS:
        return True
    try:
        float(value.replace(",", ""))
    except ValueError:
        return False
    return True


def extract_groundable_strings(data: Any) -> list[str]:
    """Unique strings in an extraction result worth looking up verbatim.

    Skips short strings, numbers and boolean-like literals; caps the result
    at ``MAX_GROUNDABLE_STRINGS`` in first-seen order.
    """
    seen: set[str] = set()
    found: list[str] = []

    def walk(value: Any) -> None:
        if len(found) >= MAX_GROUNDABLE_STRINGS:
            return
        if isinstance(value, str):
            stripped = value.strip()
            if (
                len(stripped) >= MIN_GROUNDABLE_LENGTH
                and stripped not in seen
                and not _is_non_groundable(stripped)
            ):
                seen.add(stripped)
                found.append(stripped)
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                walk(item)

    walk(data)
    return found


def ground_value(data: Any, index: DocumentIndex) -> list[GroundedSpan]:
    """Ground every groundable string in ``data`` against ``index``'s text."""
    queries = extract_groundable_strings(data)
    if not queries or not index.text:
        return []
    alignments = align_text_to_document(
        queries, index.text, normalized=index.normalized_text
    )
    return [
        GroundedSpan(
            query_text=hit.query_text,
            matched_text=hit.matched_text,
            char_start=hit.char_start,
            char_end=hit.char_end,
            match_type=hit.match_type.value,
            match_quality=round(hit.match_quality, 4),
            annotation_ids=[
                annotation.id
                for annotation in index.annotations_covering(
                    hit.char_start, hit.char_end
                )
            ],
        )
        for hit in alignments
    ]

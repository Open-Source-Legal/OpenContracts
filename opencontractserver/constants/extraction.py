"""
Constants for the extraction pipeline and its grounding step.

The values shared with the standalone extraction package are defined there
(``oc_extract.constants``, with their rationale) and re-exported here under
the server's names, so ``doc_extract_query_task``, the grounding utilities
and standalone runs cannot drift apart.
"""

from oc_extract.constants import (
    DEFAULT_EXTRACT_MODEL,
    EXTRACT_FULL_TEXT_CHAR_LIMIT,
    FUZZY_ANCHOR_MIN_NGRAM_WORDS,
    FUZZY_PER_QUERY_TIMEOUT_SECONDS,
    MAX_DOC_LENGTH_FOR_FUZZY,
    MAX_GROUNDABLE_STRINGS,
    MAX_QUERY_LENGTH_FOR_FUZZY,
    MIN_GROUNDABLE_LENGTH,
)

# Top-level key in datacell.data that holds the extraction result payload.
# This is the standard output format used by data_extract_tasks.py:
# datacell.data = {"data": <extraction_result>}
DATACELL_DATA_KEY = "data"

# Maximum number of bytes a single character can occupy in UTF-8. Used as the
# conservative bytes-per-char bound for the pre-read size guard in
# ``doc_extract_query_task``: a ``txt_extract_file`` whose byte size exceeds
# ``EXTRACT_FULL_TEXT_CHAR_LIMIT * MAX_UTF8_BYTES_PER_CHAR`` cannot possibly
# fit the character budget (even if every byte were part of a 4-byte
# codepoint), so the whole-file read is skipped instead of fetched and
# discarded. Files at or below that bound are still read and then filtered by
# the exact ``len(text) <= EXTRACT_FULL_TEXT_CHAR_LIMIT`` check, preserving
# behavior for in-range documents.
MAX_UTF8_BYTES_PER_CHAR = 4

__all__ = [
    "DATACELL_DATA_KEY",
    "DEFAULT_EXTRACT_MODEL",
    "EXTRACT_FULL_TEXT_CHAR_LIMIT",
    "FUZZY_ANCHOR_MIN_NGRAM_WORDS",
    "FUZZY_PER_QUERY_TIMEOUT_SECONDS",
    "MAX_DOC_LENGTH_FOR_FUZZY",
    "MAX_GROUNDABLE_STRINGS",
    "MAX_QUERY_LENGTH_FOR_FUZZY",
    "MAX_UTF8_BYTES_PER_CHAR",
    "MIN_GROUNDABLE_LENGTH",
]

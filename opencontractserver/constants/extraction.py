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

# Server-side failure mode (``Datacell.stacktrace`` ``failure_mode=`` prefix)
# for a cell whose creator may not read the document within the extract's
# scope. The engine's own failure modes live in ``oc_extract.constants``.
FAILURE_MODE_PERMISSION_DENIED = "permission_denied"

# Rows fetched per round trip while streaming a document's annotations into a
# cell's search index (``extracts/services/cell_document.py``).
CELL_INDEX_ANNOTATION_BATCH_SIZE = 256

__all__ = [
    "CELL_INDEX_ANNOTATION_BATCH_SIZE",
    "DATACELL_DATA_KEY",
    "FAILURE_MODE_PERMISSION_DENIED",
    "DEFAULT_EXTRACT_MODEL",
    "EXTRACT_FULL_TEXT_CHAR_LIMIT",
    "FUZZY_ANCHOR_MIN_NGRAM_WORDS",
    "FUZZY_PER_QUERY_TIMEOUT_SECONDS",
    "MAX_DOC_LENGTH_FOR_FUZZY",
    "MAX_GROUNDABLE_STRINGS",
    "MAX_QUERY_LENGTH_FOR_FUZZY",
    "MIN_GROUNDABLE_LENGTH",
]

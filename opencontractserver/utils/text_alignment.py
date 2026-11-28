"""Text alignment for grounding extracted values to source documents.

Finds extracted snippets in a document and returns character intervals using
a three-tier strategy (exact → whitespace/case-normalised → bounded fuzzy).
The implementation is shared with the standalone extraction package
(``oc_extract.grounding``); this module is its server-side import path.
Downstream code (``utils/extraction_grounding.py``) turns the intervals into
TOKEN_LABEL (PDF) or SPAN_LABEL (text/DOCX) annotations.
"""

from oc_extract.grounding import (
    AlignmentResult,
    MatchType,
    _has_anchor_ngram,
    align_text_to_document,
)

__all__ = [
    "AlignmentResult",
    "MatchType",
    "_has_anchor_ngram",
    "align_text_to_document",
]

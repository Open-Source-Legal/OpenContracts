"""
Server-side constants for the extraction pipeline.

Values shared with the standalone extraction package live in
``oc_extract.constants`` (with their rationale); import them from there.
``DEFAULT_EXTRACT_MODEL`` is re-exported because server modules outside the
extraction task resolve it too, and both must default to the same model.
"""

from oc_extract.constants import DEFAULT_EXTRACT_MODEL

# Top-level key in datacell.data that holds the extraction result payload.
# This is the standard output format used by data_extract_tasks.py:
# datacell.data = {"data": <extraction_result>}
DATACELL_DATA_KEY = "data"

# Server-side failure mode (``Datacell.stacktrace`` ``failure_mode=`` prefix)
# for a cell whose creator may not read the document within the extract's
# scope. The engine's own failure modes live in ``oc_extract.constants``.
FAILURE_MODE_PERMISSION_DENIED = "permission_denied"

# ``CorpusActionExecution.execution_metadata["skip_reason"]`` for a document a
# fieldset action skips because its runner cannot extract it in the corpus.
EXTRACT_SCOPE_SKIP_REASON = (
    "The action's runner cannot read this document in the extract's corpus."
)

# Rows fetched per round trip while streaming a document's annotations into a
# cell's search index (``extracts/services/cell_document.py``).
CELL_INDEX_ANNOTATION_BATCH_SIZE = 256

__all__ = [
    "CELL_INDEX_ANNOTATION_BATCH_SIZE",
    "DATACELL_DATA_KEY",
    "DEFAULT_EXTRACT_MODEL",
    "EXTRACT_SCOPE_SKIP_REASON",
    "FAILURE_MODE_PERMISSION_DENIED",
]

"""LLM / agent integration constants (issue #1381)."""

# Structured-extraction behaviour is defined once, in the standalone extraction
# package (``packages/opencontracts-extract``, ``oc_extract.constants``), and
# shared with the server so both pipelines budget and classify runs the same
# way. The rationale for each value lives next to its definition there:
#
# * ``STRUCTURED_OUTPUT_RETRIES`` — retries granted to the result tool
#   (pydantic-ai's default is 1; Anthropic models often need more).
# * ``TOOL_LOOP_THRESHOLD`` — same-call repetitions read as a loop; kept above
#   the retry budget so a legitimate retry is never mis-classified.
# * ``NONE_RESULT_*`` — the ``failure_mode=`` vocabulary operators grep in
#   ``Datacell.stacktrace``; renaming breaks dashboards.
# * ``EXTRACT_AGENT_REQUEST_LIMIT`` — per-run model-request ceiling (a weak
#   model otherwise loops on ``similarity_search``; capable ones commit well
#   within it).
from oc_extract.constants import (
    EXTRACT_AGENT_REQUEST_LIMIT,
    EXTRACT_DEFAULT_TEMPERATURE,
    NONE_RESULT_AGENT_COMMITTED,
    NONE_RESULT_NO_FINAL,
    NONE_RESULT_TOOL_LOOP,
    NONE_RESULT_UNKNOWN,
    NONE_RESULT_USAGE_LIMIT,
    STRUCTURED_OUTPUT_RETRIES,
    TOOL_LOOP_THRESHOLD,
)

# Low temperature for conversation-title generation: a title is a short,
# deterministic summary, so consistency matters more than creativity.
TITLE_GENERATION_TEMPERATURE = 0.3

# General-purpose default sampling temperature for the one-shot completion
# helper (``llms.completions.agenerate_text``) when a caller does not pass an
# explicit temperature. Mirrors the bare ``0.7`` default used across the agent
# API; named here so the helper signature carries no magic number.
DEFAULT_COMPLETION_TEMPERATURE = 0.7

# Default bare Anthropic model for the Claude-specific analyzer tasks
# (``doc_analysis_tasks.agentic_highlighter_claude`` / ``pii_highlighter_claude``).
# These tasks are deliberately provider-pinned — the highlighter depends on
# Claude's citations API, which no other provider (or pydantic-ai) exposes —
# so they do NOT walk the ``resolve_model_spec`` chain. The *model within the
# family* is retargetable at runtime instead: both tasks read
# ``ANTHROPIC_MODEL`` from their per-task ``settings.ANALYZER_KWARGS`` entry
# and fall back to this constant (issue #2078).
CLAUDE_ANALYZER_DEFAULT_MODEL = "claude-3-5-sonnet-latest"

__all__ = [
    "CLAUDE_ANALYZER_DEFAULT_MODEL",
    "DEFAULT_COMPLETION_TEMPERATURE",
    "EXTRACT_AGENT_REQUEST_LIMIT",
    "EXTRACT_DEFAULT_TEMPERATURE",
    "NONE_RESULT_AGENT_COMMITTED",
    "NONE_RESULT_NO_FINAL",
    "NONE_RESULT_TOOL_LOOP",
    "NONE_RESULT_UNKNOWN",
    "NONE_RESULT_USAGE_LIMIT",
    "STRUCTURED_OUTPUT_RETRIES",
    "TITLE_GENERATION_TEMPERATURE",
    "TOOL_LOOP_THRESHOLD",
]

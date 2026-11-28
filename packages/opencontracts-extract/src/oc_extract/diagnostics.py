"""Explain *why* a structured extraction produced no value.

Ported from ``opencontractserver/tasks/data_extract_tasks.py``
(``_classify_none_result`` / ``_failure_message_for_classification``) so a
``failure_mode`` written by this package means exactly what it means on a
server ``Datacell``:

* ``agent_committed_none`` — the agent called the result tool with null: a
  legitimate "not in this document" answer.
* ``usage_limit_exceeded`` — the run hit its request budget first.
* ``tool_loop_no_output`` — the agent repeated one tool call without ever
  answering.
* ``no_final_response`` — the agent never called the result tool.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Sequence
from typing import Any

from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart

from oc_extract.constants import (
    EXTRACT_AGENT_REQUEST_LIMIT,
    NONE_RESULT_AGENT_COMMITTED,
    NONE_RESULT_INVALID_OUTPUT,
    NONE_RESULT_NO_FINAL,
    NONE_RESULT_TOOL_LOOP,
    NONE_RESULT_UNKNOWN,
    NONE_RESULT_USAGE_LIMIT,
    OUTPUT_TOOL_NAME,
    TOOL_LOOP_THRESHOLD,
)
from oc_extract.models import TokenUsage


def _args_signature(raw_args: Any) -> str:
    # ``ToolCallPart.args`` is ``str | dict``; normalise the JSON-string form
    # so identical calls count as one signature whichever form arrived.
    if isinstance(raw_args, str):
        try:
            raw_args = json.loads(raw_args)
        except ValueError:
            # Not JSON: keep the raw string; it still hashes to a stable key.
            pass
    try:
        return json.dumps(raw_args, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return repr(raw_args)


def classify_none_result(
    messages: Sequence[ModelMessage] | None,
    request_limit: int = EXTRACT_AGENT_REQUEST_LIMIT,
) -> str:
    """Return one of the ``NONE_RESULT_*`` constants for a ``None`` outcome.

    ``request_limit`` must be the budget the run actually used: reaching it
    with no result-tool call is the fingerprint of ``UsageLimitExceeded``.
    """
    if not messages:
        return NONE_RESULT_UNKNOWN

    saw_final_result = False
    signatures: list[tuple[str, str]] = []
    response_count = 0
    for message in messages:
        if not isinstance(message, ModelResponse):
            continue
        response_count += 1
        for part in message.parts:
            if not isinstance(part, ToolCallPart):
                continue
            if part.tool_name.startswith(OUTPUT_TOOL_NAME):
                saw_final_result = True
            else:
                signatures.append((part.tool_name, _args_signature(part.args)))

    if saw_final_result:
        return NONE_RESULT_AGENT_COMMITTED
    # A budget hit usually also repeats a call, and is the more precise
    # diagnosis, so it is checked first.
    if response_count >= request_limit:
        return NONE_RESULT_USAGE_LIMIT
    if signatures:
        _, repeats = Counter(signatures).most_common(1)[0]
        if repeats >= TOOL_LOOP_THRESHOLD:
            return NONE_RESULT_TOOL_LOOP
    return NONE_RESULT_NO_FINAL


def failure_message(
    classification: str, request_limit: int = EXTRACT_AGENT_REQUEST_LIMIT
) -> str:
    """Human-readable explanation for a ``NONE_RESULT_*`` classification."""
    # Wording shared with the server's Datacell.stacktrace; the server tests
    # pin the ``llm_call_log`` pointer (the record field of the same name).
    if classification == NONE_RESULT_AGENT_COMMITTED:
        return (
            "The extraction agent committed to a None result — the requested "
            "information was not found in the document."
        )
    if classification == NONE_RESULT_NO_FINAL:
        return (
            "The extraction agent never produced a final structured response. "
            "This is an integration failure — either the model only emitted "
            "narrative text without ever calling the result tool, or it "
            "exhausted its tool-use budget without committing — not a "
            "statement about the document. Check ``llm_call_log`` for the "
            "raw message history."
        )
    if classification == NONE_RESULT_TOOL_LOOP:
        return (
            "The extraction agent looped on the same tool call without "
            "producing a final structured response. This is an integration "
            "failure, not a statement about the document. Check "
            "``llm_call_log`` for the repeated tool call."
        )
    if classification == NONE_RESULT_INVALID_OUTPUT:
        return (
            "The extraction agent kept submitting values that do not match the "
            "column's output type until its output retries ran out. Check "
            "``llm_call_log`` for the rejected values, and that the output "
            "type is satisfiable."
        )
    if classification == NONE_RESULT_USAGE_LIMIT:
        return (
            "The extraction agent exhausted its request budget "
            f"(request_limit={request_limit}) "
            "before producing a final structured response. This is an "
            "integration/configuration outcome, not a statement about the "
            "document — a more capable model commits well within the budget, "
            "and a budget set too low for the model/document will trip here. "
            "Check ``llm_call_log`` for the message history."
        )
    return (
        "The extraction returned None and the cause could not be classified. "
        "See ``llm_call_log`` for the full message history."
    )


def usage_from_messages(messages: Sequence[ModelMessage] | None) -> TokenUsage:
    """Sum per-response usage, which survives even when the run raised."""
    usage = TokenUsage()
    for message in messages or ():
        if isinstance(message, ModelResponse):
            usage.requests += 1
            usage.input_tokens += message.usage.input_tokens or 0
            usage.output_tokens += message.usage.output_tokens or 0
    return usage

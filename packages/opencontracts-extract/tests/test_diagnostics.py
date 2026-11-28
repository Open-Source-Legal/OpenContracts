from __future__ import annotations

import pytest
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.usage import RequestUsage

from oc_extract.constants import (
    NONE_RESULT_AGENT_COMMITTED,
    NONE_RESULT_INVALID_OUTPUT,
    NONE_RESULT_NO_FINAL,
    NONE_RESULT_TOOL_LOOP,
    NONE_RESULT_UNKNOWN,
    NONE_RESULT_USAGE_LIMIT,
    TOOL_LOOP_THRESHOLD,
)
from oc_extract.diagnostics import (
    classify_none_result,
    failure_message,
    usage_from_messages,
)

PROMPT = ModelRequest(parts=[UserPromptPart("What is the governing law?")])


def call(tool: str, args) -> ModelResponse:
    return ModelResponse(parts=[ToolCallPart(tool, args)])


def test_empty_history_is_unknown():
    assert classify_none_result(None) == NONE_RESULT_UNKNOWN
    assert classify_none_result([]) == NONE_RESULT_UNKNOWN


def test_result_tool_call_means_the_agent_committed():
    history = [
        PROMPT,
        call("search_annotations", {"query": "law"}),
        call("final_result", {"response": None}),
    ]
    assert classify_none_result(history) == NONE_RESULT_AGENT_COMMITTED


def test_narration_without_result_is_no_final_response():
    history = [PROMPT, ModelResponse(parts=[TextPart("I think it is Delaware.")])]
    assert classify_none_result(history) == NONE_RESULT_NO_FINAL


def test_repeated_identical_calls_are_a_tool_loop_across_arg_encodings():
    # pydantic-ai may deliver the same arguments as a dict or a JSON string.
    calls = [
        (
            call("search_annotations", {"query": "law", "limit": 5})
            if i % 2
            else call("search_annotations", '{"limit": 5, "query": "law"}')
        )
        for i in range(TOOL_LOOP_THRESHOLD)
    ]
    assert classify_none_result([PROMPT, *calls]) == NONE_RESULT_TOOL_LOOP


def test_distinct_calls_below_budget_are_not_a_loop():
    calls = [call("search_annotations", {"query": f"q{i}"}) for i in range(5)]
    assert classify_none_result([PROMPT, *calls]) == NONE_RESULT_NO_FINAL


def test_hitting_the_request_budget_wins_over_loop_detection():
    calls = [call("search_annotations", {"query": "law"}) for _ in range(6)]
    assert classify_none_result([PROMPT, *calls], request_limit=6) == (
        NONE_RESULT_USAGE_LIMIT
    )


@pytest.mark.parametrize(
    "mode, fragment",
    [
        (NONE_RESULT_AGENT_COMMITTED, "not found in the document"),
        (NONE_RESULT_NO_FINAL, "integration failure"),
        (NONE_RESULT_TOOL_LOOP, "looped"),
        (NONE_RESULT_INVALID_OUTPUT, "output type"),
        (NONE_RESULT_UNKNOWN, "could not be classified"),
    ],
)
def test_failure_messages(mode, fragment):
    assert fragment in failure_message(mode)


@pytest.mark.parametrize(
    "mode",
    [
        NONE_RESULT_NO_FINAL,
        NONE_RESULT_TOOL_LOOP,
        NONE_RESULT_USAGE_LIMIT,
        NONE_RESULT_INVALID_OUTPUT,
        NONE_RESULT_UNKNOWN,
    ],
)
def test_failure_messages_point_at_the_message_history(mode):
    # ``llm_call_log`` is both the server Datacell field and the record field.
    assert "llm_call_log" in failure_message(mode)


def test_usage_limit_message_reports_the_budget_in_force():
    assert "request_limit=7" in failure_message(NONE_RESULT_USAGE_LIMIT, 7)


def test_usage_sums_responses_only():
    history = [
        PROMPT,
        ModelResponse(
            parts=[TextPart("a")], usage=RequestUsage(input_tokens=10, output_tokens=2)
        ),
        ModelResponse(
            parts=[TextPart("b")], usage=RequestUsage(input_tokens=15, output_tokens=3)
        ),
    ]
    usage = usage_from_messages(history)
    assert (usage.requests, usage.input_tokens, usage.output_tokens) == (2, 25, 5)
    assert usage_from_messages(None).requests == 0

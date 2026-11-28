"""A deterministic stand-in for an LLM, built on pydantic-ai's ``FunctionModel``.

A script is a list of steps keyed by a substring of the cell's user prompt
(the column query). Each model turn plays the next step: a tool call, a
final answer (a value or a function of the tool results seen so far), plain
text, or an exception. Tool calls go through the real pydantic-ai loop, so
the package's tools execute for real against the real index.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Union

from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel


@dataclass(frozen=True)
class Call:
    tool: str
    args: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Answer:
    """Commit ``value``; a callable receives ``ToolResults`` and returns it."""

    value: Any


@dataclass(frozen=True)
class Say:
    text: str


@dataclass(frozen=True)
class Raise:
    error: Exception


Step = Union[Call, Answer, Say, Raise, Callable[["ToolResults"], Any]]


class ToolResults(list):
    """Tool return payloads of the conversation so far, oldest first."""

    def last(self, tool: str | None = None) -> Any:
        for name, content in reversed(self):
            if tool is None or name == tool:
                return content
        raise LookupError(f"no {tool or 'tool'} result yet")


@dataclass
class ScriptedLLM:
    scripts: dict[str, list[Step]]
    #: Every (prompt, AgentInfo) the model was called with, for assertions.
    calls: list[tuple[str, AgentInfo]] = field(default_factory=list)

    def model(self) -> FunctionModel:
        return FunctionModel(self._respond, model_name="scripted")

    def _respond(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        prompt = _user_prompt(messages)
        self.calls.append((prompt, info))
        script = next(
            (steps for key, steps in self.scripts.items() if key in prompt), None
        )
        if script is None:
            raise AssertionError(f"No script matches prompt: {prompt[:120]!r}")
        turn = sum(isinstance(m, ModelResponse) for m in messages)
        step = script[min(turn, len(script) - 1)]
        results = _tool_results(messages)
        if callable(step) and not isinstance(step, (Call, Answer, Say, Raise)):
            step = step(results)
        if isinstance(step, Raise):
            raise step.error
        if isinstance(step, Say):
            return ModelResponse(parts=[TextPart(step.text)])
        if isinstance(step, Call):
            return ModelResponse(parts=[ToolCallPart(step.tool, step.args)])
        assert isinstance(step, Answer)
        value = step.value(results) if callable(step.value) else step.value
        output_tool = info.output_tools[0].name
        return ModelResponse(parts=[ToolCallPart(output_tool, {"response": value})])


def _user_prompt(messages: list[ModelMessage]) -> str:
    for message in messages:
        if isinstance(message, ModelRequest):
            for part in message.parts:
                if isinstance(part, UserPromptPart) and isinstance(part.content, str):
                    return part.content
    return ""


def _tool_results(messages: list[ModelMessage]) -> ToolResults:
    results = ToolResults()
    for message in messages:
        if isinstance(message, ModelRequest):
            for part in message.parts:
                if isinstance(part, ToolReturnPart):
                    results.append((part.tool_name, part.content))
    return results

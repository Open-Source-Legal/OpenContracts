"""Model-spec helpers: provider detection, temperature, API routing."""

from __future__ import annotations

from typing import Union

from pydantic_ai.models import Model

from oc_extract.constants import (
    ANTHROPIC_EXTRACT_TEMPERATURE,
    EXTRACT_DEFAULT_TEMPERATURE,
    OPENAI_RESPONSES_ONLY_PREFIXES,
)

ModelSpec = Union[str, Model]

_OPENAI_PREFIX = "openai:"
_OPENAI_RESPONSES_PREFIX = "openai-responses:"


def model_label(model: ModelSpec) -> str:
    """A printable ``provider:name`` label for a spec or a model instance."""
    if isinstance(model, str):
        return model
    return f"{model.system}:{model.model_name}"


def is_anthropic_model(model: ModelSpec | None) -> bool:
    """True for ``anthropic:...`` specs and any model name containing ``claude``.

    ``None`` / ``""`` (no model chosen yet) is not Anthropic. Also the
    server's implementation (``opencontractserver/utils/llm.py``).
    """
    if not model:
        return False
    name = model_label(model).lower()
    return name.startswith("anthropic:") or "claude" in name


def resolve_temperature(model: ModelSpec, explicit: float | None) -> float:
    """An explicit temperature wins; otherwise Anthropic runs at 0 (#1381)."""
    if explicit is not None:
        return explicit
    if is_anthropic_model(model):
        return ANTHROPIC_EXTRACT_TEMPERATURE
    return EXTRACT_DEFAULT_TEMPERATURE


def requires_responses_api(model_name: str) -> bool:
    """Whether an OpenAI model only takes function tools on ``/v1/responses``.

    Anchored on a delimiter so ``gpt-5.6`` does not match a different
    ``gpt-5.60`` (server: ``llms/model_factory.py::requires_responses_api``).
    """
    return any(
        model_name == prefix or model_name.startswith((f"{prefix}-", f"{prefix}."))
        for prefix in OPENAI_RESPONSES_ONLY_PREFIXES
    )


def resolve_model(model: ModelSpec) -> ModelSpec:
    """Route ``openai:`` specs that need it onto the Responses API.

    Every extraction run carries function tools, which those models reject on
    Chat Completions. Model instances are returned untouched.
    """
    if isinstance(model, str) and model.startswith(_OPENAI_PREFIX):
        name = model[len(_OPENAI_PREFIX) :]
        if requires_responses_api(name):
            return _OPENAI_RESPONSES_PREFIX + name
    return model

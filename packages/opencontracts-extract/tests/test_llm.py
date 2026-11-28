from __future__ import annotations

import pytest
from pydantic_ai.models.test import TestModel

from oc_extract.constants import (
    ANTHROPIC_EXTRACT_TEMPERATURE,
    EXTRACT_DEFAULT_TEMPERATURE,
)
from oc_extract.llm import (
    is_anthropic_model,
    model_label,
    requires_responses_api,
    resolve_model,
    resolve_temperature,
)


@pytest.mark.parametrize(
    "spec, expected",
    [
        ("anthropic:claude-sonnet-5-5", True),
        ("bedrock:us.anthropic.claude-opus-5-5", True),
        ("openai:gpt-4o-mini", False),
        ("google-gla:gemini-2.5-pro", False),
    ],
)
def test_anthropic_detection(spec, expected):
    assert is_anthropic_model(spec) is expected


def test_no_model_is_not_anthropic():
    assert is_anthropic_model(None) is False
    assert is_anthropic_model("") is False


def test_temperature_rules():
    assert (
        resolve_temperature("anthropic:claude-x", None) == ANTHROPIC_EXTRACT_TEMPERATURE
    )
    assert resolve_temperature("openai:gpt-4o", None) == EXTRACT_DEFAULT_TEMPERATURE
    assert resolve_temperature("anthropic:claude-x", 0.5) == 0.5


@pytest.mark.parametrize(
    "name, expected",
    [
        ("gpt-5.6", True),
        ("gpt-5.6-luna", True),
        ("gpt-5.6.1", True),
        ("gpt-5.60-mini", False),
        ("gpt-4o", False),
    ],
)
def test_responses_api_prefix_is_delimiter_anchored(name, expected):
    assert requires_responses_api(name) is expected


def test_resolve_model_routes_only_openai_specs_that_need_it():
    assert resolve_model("openai:gpt-5.6-sol") == "openai-responses:gpt-5.6-sol"
    assert resolve_model("openai:gpt-4o-mini") == "openai:gpt-4o-mini"
    assert resolve_model("anthropic:gpt-5.6") == "anthropic:gpt-5.6"
    model = TestModel()
    assert resolve_model(model) is model
    assert model_label(model) == "test:test"


def test_real_model_requests_are_blocked_inside_the_package_suite():
    from pydantic_ai import models

    assert models.ALLOW_MODEL_REQUESTS is False

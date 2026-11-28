"""``extract_column`` end to end against a scripted model."""

from __future__ import annotations

import pytest
from pydantic_ai.models.function import FunctionModel
from scripted_llm import Answer, Call, Raise, Say, ScriptedLLM

from oc_extract.constants import (
    ANTHROPIC_EXTRACT_TEMPERATURE,
    EXTRACT_DEFAULT_TEMPERATURE,
    FAILURE_MODE_EXCEPTION,
    FAILURE_MODE_INVALID_COLUMN,
    NONE_RESULT_AGENT_COMMITTED,
    NONE_RESULT_INVALID_OUTPUT,
    NONE_RESULT_NO_FINAL,
    NONE_RESULT_USAGE_LIMIT,
)
from oc_extract.engine import DocumentContext, EngineConfig, extract_column
from oc_extract.models import Column, ExtractionStatus

GOVERNING_LAW = Column(
    id="col-law",
    name="Governing Law",
    query="Which jurisdiction's law governs this agreement?",
    output_type="str",
)


def context(index, semantic=None) -> DocumentContext:
    return DocumentContext(
        document=index.document, index=index, semantic_search=semantic
    )


async def run(index, column, steps, **config) -> tuple:
    llm = ScriptedLLM({"": steps})
    record = await extract_column(
        context(index, config.pop("semantic", None)),
        column,
        fieldset_id="fs-nda",
        config=EngineConfig(model=llm.model(), **config),
    )
    return record, llm


async def test_completed_record_carries_value_citations_and_grounding(nda_index):
    record, llm = await run(
        nda_index,
        GOVERNING_LAW,
        [
            Call("search_annotations", {"query": "governing law"}),
            Call("get_annotation", {"annotation_id": "a-s3-1"}),
            Answer(lambda results: "the State of Delaware"),
        ],
    )
    assert record.status is ExtractionStatus.COMPLETED
    assert record.data == "the State of Delaware"
    # Search hits come first (the heading matches the phrase verbatim), then
    # the paragraph the agent opened.
    assert record.sources[0] == "a-s3"
    assert "a-s3-1" in record.sources
    [span] = record.grounding
    assert nda_index.text[span.char_start : span.char_end] == "the State of Delaware"
    assert span.annotation_ids[:2] == ["a-gl-clause", "a-s3-1"]
    assert record.usage.requests == 3
    assert record.model == "function:scripted"
    assert record.llm_call_log is None
    assert record.failure_mode is None and record.error is None

    prompt, info = llm.calls[0]
    assert prompt.startswith(GOVERNING_LAW.query)
    assert '<user_content label="document text">' in prompt  # short doc inlined
    assert info.model_settings["temperature"] == EXTRACT_DEFAULT_TEMPERATURE
    assert {t.name for t in info.function_tools} >= {
        "search_annotations",
        "get_subtree_text",
    }
    assert "similarity_search" not in {t.name for t in info.function_tools}
    assert "Acme / Globex Mutual NDA" in info.instructions


async def test_structured_list_values_are_serialised(nda_index):
    column = Column(
        id="col-sig",
        name="Signatories",
        query="List each signatory.",
        output_type="name: str\nparty: str",
        extract_is_list=True,
    )
    record, _ = await run(
        nda_index,
        column,
        [
            Call("get_subtree_text", {"annotation_id": "a-s4"}),
            Answer(
                [
                    {"name": "Jane Roe", "party": "Acme Corporation"},
                    {"name": "John Smith", "party": "Globex Industries LLC"},
                ]
            ),
        ],
    )
    assert record.status is ExtractionStatus.COMPLETED
    assert record.data == [
        {"name": "Jane Roe", "party": "Acme Corporation"},
        {"name": "John Smith", "party": "Globex Industries LLC"},
    ]
    assert {s.query_text for s in record.grounding} == {
        "Jane Roe",
        "Acme Corporation",
        "John Smith",
        "Globex Industries LLC",
    }


async def test_explicit_null_is_not_found_not_failure(nda_index):
    column = Column(
        id="c", name="Non-Solicit", query="Is there a non-solicit?", output_type="str"
    )
    record, _ = await run(
        nda_index,
        column,
        [Call("search_annotations", {"query": "non-solicitation"}), Answer(None)],
    )
    assert record.status is ExtractionStatus.NOT_FOUND
    assert record.failure_mode == NONE_RESULT_AGENT_COMMITTED
    assert record.data is None and record.error is None


async def test_invalid_column_fails_without_calling_the_model(nda_index):
    column = Column(id="c", name="Bad", query="q", output_type="Decimal")
    record, llm = await run(nda_index, column, [Answer("x")])
    assert record.status is ExtractionStatus.FAILED
    assert record.failure_mode == FAILURE_MODE_INVALID_COLUMN
    assert "Decimal" in record.error
    assert llm.calls == []


async def test_provider_errors_become_exception_records(nda_index):
    record, _ = await run(
        nda_index,
        GOVERNING_LAW,
        [
            Call("search_annotations", {"query": "law"}),
            Raise(ConnectionError("503 from provider")),
        ],
        include_llm_log=True,
    )
    assert record.status is ExtractionStatus.FAILED
    assert record.failure_mode == FAILURE_MODE_EXCEPTION
    assert record.error == "ConnectionError: 503 from provider"
    assert record.usage.requests == 1
    assert record.llm_call_log  # history up to the failure is kept


async def test_values_that_never_validate_are_invalid_output(nda_index):
    column = Column(id="c", name="Term", query="How many years?", output_type="int")
    record, _ = await run(nda_index, column, [Answer("five years")], output_retries=1)
    assert record.status is ExtractionStatus.FAILED
    assert record.failure_mode == NONE_RESULT_INVALID_OUTPUT


async def test_narration_only_is_no_final_response(nda_index):
    record, _ = await run(
        nda_index, GOVERNING_LAW, [Say("It is probably Delaware.")], output_retries=1
    )
    assert record.status is ExtractionStatus.FAILED
    assert record.failure_mode == NONE_RESULT_NO_FINAL


async def test_request_budget(nda_index):
    record, llm = await run(
        nda_index,
        GOVERNING_LAW,
        [Call("search_annotations", {"query": "law"})],
        request_limit=3,
        include_llm_log=True,
    )
    assert record.status is ExtractionStatus.FAILED
    assert record.failure_mode == NONE_RESULT_USAGE_LIMIT
    assert "request_limit=3" in record.error
    assert len(llm.calls) == 3
    assert any(m["kind"] == "response" for m in record.llm_call_log)


async def test_long_documents_rely_on_tools_not_inlined_text(nda_index):
    _, llm = await run(nda_index, GOVERNING_LAW, [Answer("x")], full_text_char_limit=50)
    prompt, _ = llm.calls[0]
    assert "document text" not in prompt


async def test_semantic_search_tool_follows_the_context(nda_index):
    async def semantic(query, limit):
        return [("a-s3-1", 0.8)]

    record, llm = await run(
        nda_index,
        GOVERNING_LAW,
        [
            Call("similarity_search", {"query": "which law applies"}),
            Answer("Delaware law"),
        ],
        semantic=semantic,
    )
    _, info = llm.calls[0]
    assert "similarity_search" in {t.name for t in info.function_tools}
    assert "similarity_search" in info.instructions
    assert record.sources == ["a-s3-1"]

    _, without = await run(
        nda_index,
        GOVERNING_LAW,
        [Answer("x")],
        semantic=semantic,
        semantic_search=False,
    )
    assert "similarity_search" not in {
        t.name for t in without.calls[0][1].function_tools
    }


@pytest.mark.parametrize(
    "explicit, expected", [(None, ANTHROPIC_EXTRACT_TEMPERATURE), (0.7, 0.7)]
)
async def test_claude_models_run_cold_unless_pinned(nda_index, explicit, expected):
    llm = ScriptedLLM({"": [Answer("Delaware")]})
    model = FunctionModel(llm._respond, model_name="claude-scripted")
    record = await extract_column(
        context(nda_index),
        GOVERNING_LAW,
        fieldset_id="fs-nda",
        config=EngineConfig(model=model, temperature=explicit, ground_results=False),
    )
    assert record.status is ExtractionStatus.COMPLETED
    assert record.grounding == []
    assert llm.calls[0][1].model_settings["temperature"] == expected

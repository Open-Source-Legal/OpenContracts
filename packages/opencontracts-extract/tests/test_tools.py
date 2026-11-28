"""Each tool, executed through a real pydantic-ai agent loop."""

from __future__ import annotations

from typing import Any, Optional

from pydantic_ai import Agent, ToolOutput
from scripted_llm import Answer, Call, ScriptedLLM

from oc_extract.constants import MAX_TEXT_SLICE_CHARS
from oc_extract.tools import ExtractionDeps, build_tools


async def run_tool(
    index, tool: str, args: dict[str, Any], *, semantic=None
) -> tuple[Any, ExtractionDeps]:
    captured: list[Any] = []

    def record(results):
        captured.append(results.last(tool))
        return None

    llm = ScriptedLLM({"": [Call(tool, args), Answer(record)]})
    deps = ExtractionDeps(index=index, semantic_search=semantic)
    agent = Agent(
        llm.model(),
        output_type=ToolOutput(Optional[str], name="final_result"),
        deps_type=ExtractionDeps,
        tools=build_tools(semantic_search=semantic is not None),
    )
    await agent.run("extract", deps=deps)
    return captured[0], deps


async def test_search_returns_hierarchy_context_and_cites(nda_index):
    hits, deps = await run_tool(
        nda_index, "search_annotations", {"query": "confidentiality survive years"}
    )
    top = hits[0]
    assert top["annotation_id"] == "a-s2-1"
    assert top["section_path"] == ["MUTUAL NON-DISCLOSURE AGREEMENT", "2. Term"]
    assert top["parent_id"] == "a-s2" and top["child_count"] == 0
    assert deps.cited_annotation_ids[0] == "a-s2-1"


async def test_search_label_filter_and_limit_clamp(nda_index):
    hits, _ = await run_tool(
        nda_index,
        "search_annotations",
        {"query": "delaware", "label": "Governing Law Clause", "limit": 500},
    )
    assert [h["annotation_id"] for h in hits] == ["a-gl-clause"]
    assert hits[0]["structural"] is False


async def test_outline_lists_sections(nda_index):
    outline, deps = await run_tool(nda_index, "get_document_outline", {"max_depth": 1})
    assert outline["document_title"] == "Acme / Globex Mutual NDA"
    sections = [n["text"] for n in outline["outline"] if n["depth"] == 1]
    assert "3. Governing Law" in sections
    assert deps.cited_annotation_ids == []


async def test_get_annotation_shows_ancestors_and_children(nda_index):
    result, deps = await run_tool(
        nda_index, "get_annotation", {"annotation_id": "a-s3"}
    )
    assert result["text"] == "3. Governing Law"
    assert [a["annotation_id"] for a in result["ancestors"]] == ["a-title"]
    assert [c["annotation_id"] for c in result["children"]] == ["a-s3-1"]
    assert deps.cited_annotation_ids == ["a-s3"]


async def test_unknown_ids_return_an_error_payload(nda_index):
    result, deps = await run_tool(
        nda_index, "get_annotation", {"annotation_id": "nope"}
    )
    assert "No annotation" in result["error"]
    subtree, _ = await run_tool(
        nda_index, "get_subtree_text", {"annotation_id": "nope"}
    )
    assert "error" in subtree
    assert deps.cited_annotation_ids == []


async def test_subtree_text_reads_a_whole_section(nda_index):
    result, deps = await run_tool(
        nda_index, "get_subtree_text", {"annotation_id": "a-s4"}
    )
    assert result["text"].splitlines() == [
        "4. Signatures",
        "Acme Corporation, by Jane Roe, Chief Executive Officer",
        "Globex Industries LLC, by John Smith, Managing Member",
    ]
    assert deps.cited_annotation_ids == ["a-s4"]


async def test_labels_and_text_slices(nda_index):
    labels, _ = await run_tool(nda_index, "list_annotation_labels", {})
    assert labels["Section Header"] == 4
    window, _ = await run_tool(
        nda_index, "load_document_text", {"start": -5, "end": 31}
    )
    assert window["text"] == "MUTUAL NON-DISCLOSURE AGREEMENT"
    assert (
        window["start"] == 0 and window["chars_remaining"] == len(nda_index.text) - 31
    )
    capped, _ = await run_tool(
        nda_index, "load_document_text", {"start": 0, "end": 10**9}
    )
    assert capped["end"] == min(len(nda_index.text), MAX_TEXT_SLICE_CHARS)


async def test_similarity_search_maps_hits_onto_the_index(nda_index):
    queries: list[tuple[str, int]] = []

    async def semantic(query: str, limit: int):
        queries.append((query, limit))
        return [("a-s2-1", 0.91), ("not-in-this-document", 0.5)]

    hits, deps = await run_tool(
        nda_index, "similarity_search", {"query": "how long", "k": 3}, semantic=semantic
    )
    assert queries == [("how long", 3)]
    assert [(h["annotation_id"], h["score"]) for h in hits] == [("a-s2-1", 0.91)]
    assert deps.cited_annotation_ids == ["a-s2-1"]


async def test_similarity_search_failures_are_reported_to_the_model(nda_index):
    async def broken(query: str, limit: int):
        raise RuntimeError("embedder offline")

    result, _ = await run_tool(
        nda_index, "similarity_search", {"query": "term"}, semantic=broken
    )
    assert "embedder offline" in result["error"]


def test_semantic_tool_only_registered_when_available():
    names = {t.name for t in build_tools(semantic_search=False)}
    assert "similarity_search" not in names
    assert "similarity_search" in {t.name for t in build_tools(semantic_search=True)}

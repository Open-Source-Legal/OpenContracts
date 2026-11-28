"""The whole pipeline: API → index → agent tools → one JSONL per column."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from fake_opencontracts import API_HOST, TOKEN, FakeOpenContracts
from scripted_llm import Answer, Call, Raise, ScriptedLLM, ToolResults

from conftest import requires_golden_schema
from oc_extract.constants import (
    FAILURE_MODE_DOCUMENT_LOAD,
    MANIFEST_FILENAME,
    NONE_RESULT_AGENT_COMMITTED,
    NONE_RESULT_USAGE_LIMIT,
)
from oc_extract.engine import EngineConfig
from oc_extract.runner import ConfigurationError, run_extraction
from oc_extract.sources import DocumentSelection, OpenContractsGraphQLSource

PARTY_NAMES = [
    "Acme Corporation",
    "Globex Industries LLC",
    "Initech Inc.",
    "Penetrode Ltd.",
]
EXPECTED_FILES = [
    "parties.jsonl",
    "effective-date.jsonl",
    "governing-law.jsonl",
    "term-years.jsonl",
    "has-non-solicit.jsonl",
    "signatories.jsonl",
]


def texts(payload) -> str:
    if isinstance(payload, list):
        return "\n".join(hit["text"] for hit in payload)
    return payload.get("text", "") if isinstance(payload, dict) else ""


def parties(results: ToolResults):
    if not results:
        return Call(
            "similarity_search", {"query": "agreement entered into by and between"}
        )
    found = texts(results.last())
    return Answer([name for name in PARTY_NAMES if name in found])


def effective_date(results: ToolResults):
    if not results:
        return Call(
            "search_annotations", {"query": "effective date entered into as of"}
        )
    match = re.search(r"as of (\w+ \d{1,2}, \d{4})", texts(results.last()))
    return Answer(match.group(1) if match else None)


def governing_law(results: ToolResults):
    if not results:
        return Call(
            "search_annotations",
            {"query": "governed by laws", "label": "Governing Law Clause"},
        )
    if len(results) == 1:
        if results.last():
            return Call(
                "get_annotation", {"annotation_id": results.last()[0]["annotation_id"]}
            )
        return Call("search_annotations", {"query": "governed by the laws"})
    if len(results) == 2 and isinstance(results.last(), list):
        return Call(
            "get_annotation", {"annotation_id": results.last()[0]["annotation_id"]}
        )
    annotation = results.last("get_annotation")
    context = (
        " / ".join(a["text"] for a in annotation["ancestors"])
        + " "
        + annotation["text"]
    )
    match = re.search(r"laws of (the State of \w+|England and Wales)", context)
    return Answer(match.group(1) if match else None)


def term_years(results: ToolResults):
    if not results:
        return Call("get_document_outline", {"max_depth": 1})
    if len(results) == 1:
        section = next(
            (n for n in results.last()["outline"] if n["text"].endswith("Term")), None
        )
        if section is None:
            return Answer(None)
        return Call("get_subtree_text", {"annotation_id": section["annotation_id"]})
    match = re.search(r"\((\d+)\) years", results.last()["text"])
    return Answer(int(match.group(1)) if match else None)


def non_solicit(results: ToolResults):
    queries = ["non-solicitation", "solicit hire employees", "restrictive covenants"]
    if len(results) < len(queries):
        return Call("search_annotations", {"query": queries[len(results)]})
    return Answer(False)


def signatories(results: ToolResults):
    if not results:
        return Call("get_document_outline", {"max_depth": 1})
    outline = results[0][1]["outline"]
    section = next((n for n in outline if n["text"].endswith("Signatures")), None)
    if section is None:
        # Weak-model pathology: keep searching the same thing forever.
        return Call("search_annotations", {"query": "signature block"})
    if len(results) == 1:
        return Call("get_subtree_text", {"annotation_id": section["annotation_id"]})
    rows = re.findall(r"^(.+?), by (.+?),", results.last()["text"], flags=re.M)
    return Answer([{"name": name, "party": party} for party, name in rows])


def analyst() -> ScriptedLLM:
    return ScriptedLLM(
        {
            "Who are the parties": [parties],
            "effective date": [effective_date],
            "jurisdiction's law": [governing_law],
            "How many years": [term_years],
            "non-solicitation": [non_solicit],
            "signatory": [signatories],
        }
    )


def read_jsonl(path: Path) -> dict[str, dict]:
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return {line["document_title"]: line for line in lines}


@requires_golden_schema
async def test_fieldset_over_graphql_writes_one_jsonl_per_column(bundle, tmp_path):
    server = FakeOpenContracts(bundle)
    llm = analyst()
    async with OpenContractsGraphQLSource(
        f"http://{API_HOST}", token=TOKEN, http_client=server.client()
    ) as source:
        result = await run_extraction(
            source,
            fieldset_id=server.gid("FieldsetType", "fs-nda"),
            selection=DocumentSelection(
                corpus_id=server.gid("CorpusType", "corpus-ndas")
            ),
            output_dir=tmp_path,
            config=EngineConfig(model=llm.model(), request_limit=6),
            concurrency=3,
        )
    g = server.gid
    acme, initech = "Acme / Globex Mutual NDA", "Initech Supplier NDA"

    assert [p.name for p in result.files] == EXPECTED_FILES
    assert result.document_count == 2
    assert [(c.name, r.value) for c, r in result.skipped_columns] == [
        ("Reviewer Notes", "manual_entry"),
        ("Clause Risk Score", "custom_task"),
    ]
    files = {p.name: read_jsonl(p) for p in result.files}
    assert all(len(rows) == 2 for rows in files.values())

    # Parties: semantic search through the API, grounded on both text kinds.
    rows = files["parties.jsonl"]
    assert rows[acme]["data"] == ["Acme Corporation", "Globex Industries LLC"]
    assert rows[acme]["sources"][0] == g("AnnotationType", "a-preamble")
    assert {s["annotation_ids"][0] for s in rows[acme]["grounding"]} == {
        g("AnnotationType", "a-preamble")
    }
    # Initech has no text extract: grounding runs on text rebuilt from structure.
    assert rows[initech]["data"] == ["Initech Inc.", "Penetrode Ltd."]
    assert rows[initech]["grounding"][0]["annotation_ids"] == [
        g("AnnotationType", "b-intro")
    ]

    rows = files["effective-date.jsonl"]
    assert (rows[acme]["status"], rows[acme]["data"]) == ("completed", "March 3, 2025")
    assert rows[initech]["status"] == "not_found"
    assert rows[initech]["failure_mode"] == NONE_RESULT_AGENT_COMMITTED

    # Governing law: the corpus-scoped, non-structural label is reachable and
    # its ancestors (from parent links) carry the context.
    rows = files["governing-law.jsonl"]
    assert rows[acme]["data"] == "the State of Delaware"
    assert rows[acme]["sources"][0] == g("AnnotationType", "a-gl-clause")
    assert rows[initech]["data"] == "England and Wales"

    rows = files["term-years.jsonl"]
    assert rows[acme]["data"] == 5 and rows[acme]["output_type"] == "int"
    assert rows[acme]["sources"] == [g("AnnotationType", "a-s2")]
    assert rows[initech]["status"] == "not_found"

    rows = files["has-non-solicit.jsonl"]
    assert [rows[t]["data"] for t in (acme, initech)] == [False, False]
    assert rows[acme]["usage"]["requests"] == 4

    rows = files["signatories.jsonl"]
    assert rows[acme]["data"] == [
        {"name": "Jane Roe", "party": "Acme Corporation"},
        {"name": "John Smith", "party": "Globex Industries LLC"},
    ]
    assert rows[initech]["status"] == "failed"
    assert rows[initech]["failure_mode"] == NONE_RESULT_USAGE_LIMIT

    manifest = json.loads((tmp_path / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert manifest["fieldset"] == {
        "id": g("FieldsetType", "fs-nda"),
        "name": "NDA Key Terms",
    }
    assert manifest["model"] == "function:scripted"
    assert [c["file"] for c in manifest["columns"]] == EXPECTED_FILES
    assert manifest["columns"][-1]["counts"] == {"completed": 1, "failed": 1}
    assert result.failed_count == 1

    # Each document's text and annotation tree is loaded once and shared by
    # all six columns.
    operations = [name for name, _ in server.operations]
    assert operations.count("OcExtractAnnotations") == 2
    assert operations.count("OcExtractFieldset") == 1
    media = [r for r in server.requests if r.url.path.startswith("/media/")]
    assert len(media) == 1
    semantic = [v for name, v in server.operations if name == "OcExtractSemanticSearch"]
    assert {v["corpusId"] for v in semantic} == {g("CorpusType", "corpus-ndas")}


@requires_golden_schema
async def test_extract_selection_brings_fieldset_and_corpus(bundle, tmp_path):
    server = FakeOpenContracts(bundle)
    async with OpenContractsGraphQLSource(
        f"http://{API_HOST}", token=TOKEN, http_client=server.client()
    ) as source:
        result = await run_extraction(
            source,
            extract_id="1",
            output_dir=tmp_path,
            config=EngineConfig(model=analyst().model(), request_limit=6),
        )
    assert result.document_count == 1
    law = read_jsonl(tmp_path / "governing-law.jsonl")["Acme / Globex Mutual NDA"]
    assert law["sources"][0] == server.gid("AnnotationType", "a-gl-clause")
    manifest = json.loads((tmp_path / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert manifest["extract_id"] == "1"
    assert manifest["corpus_id"] == server.gid("CorpusType", "corpus-ndas")


@requires_golden_schema
async def test_documents_that_fail_to_load_are_recorded_per_cell(bundle, tmp_path):
    server = FakeOpenContracts(bundle)
    server.broken_documents.add("doc-initech")
    async with OpenContractsGraphQLSource(
        f"http://{API_HOST}", token=TOKEN, http_client=server.client()
    ) as source:
        result = await run_extraction(
            source,
            fieldset_id="1",
            selection=DocumentSelection(corpus_id="1"),
            output_dir=tmp_path,
            config=EngineConfig(model=analyst().model(), request_limit=6),
        )
    for path in result.files:
        rows = read_jsonl(path)
        assert (
            rows["Initech Supplier NDA"]["failure_mode"] == FAILURE_MODE_DOCUMENT_LOAD
        )
        assert "Annotation service unavailable" in rows["Initech Supplier NDA"]["error"]
        assert rows["Acme / Globex Mutual NDA"]["status"] == "completed"


@requires_golden_schema
async def test_resume_reruns_only_unsettled_cells(bundle, tmp_path):
    server = FakeOpenContracts(bundle)

    async def run(llm: ScriptedLLM, *, resume: bool):
        async with OpenContractsGraphQLSource(
            f"http://{API_HOST}", token=TOKEN, http_client=server.client()
        ) as source:
            return await run_extraction(
                source,
                fieldset_id="1",
                selection=DocumentSelection(corpus_id="1"),
                output_dir=tmp_path,
                config=EngineConfig(model=llm.model(), request_limit=6),
                resume=resume,
            )

    flaky = analyst()
    flaky.scripts["effective date"] = [Raise(TimeoutError("provider timed out"))]
    first = await run(flaky, resume=False)
    # Two timeouts plus Initech's looping signatories cell.
    assert first.failed_count == 3

    steady = analyst()
    second = await run(steady, resume=True)
    rerun = {prompt.split("\n")[0] for prompt, _ in steady.calls}
    assert rerun == {
        "What is the effective date of the agreement?",
        "List each signatory and the party they sign for.",
    }
    dates = read_jsonl(tmp_path / "effective-date.jsonl")
    assert dates["Acme / Globex Mutual NDA"]["status"] == "completed"
    assert dates["Initech Supplier NDA"]["status"] == "not_found"
    for path in second.files:
        lines = path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 2, path.name  # failed lines replaced, not duplicated
    assert second.failed_count == 1
    assert {c.column.name: c.counts for c in second.columns}["Parties"] == {
        "completed": 2
    }


async def test_resume_refuses_another_fieldsets_directory(bundle_source, tmp_path):
    (tmp_path / MANIFEST_FILENAME).write_text(
        json.dumps({"fieldset": {"id": "fs-other"}}), encoding="utf-8"
    )
    with pytest.raises(ConfigurationError, match="fs-other"):
        await run_extraction(
            bundle_source,
            fieldset_id="fs-nda",
            selection=DocumentSelection(corpus_id="corpus-ndas"),
            output_dir=tmp_path,
            config=EngineConfig(model="test"),
            resume=True,
        )


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({}, "exactly one of selection or extract_id"),
        (
            {"selection": DocumentSelection(corpus_id="c"), "extract_id": "1"},
            "exactly one of selection or extract_id",
        ),
        (
            {"selection": DocumentSelection(corpus_id="c"), "concurrency": 0},
            "concurrency",
        ),
        ({"selection": DocumentSelection(corpus_id="c")}, "fieldset id is required"),
    ],
)
async def test_invalid_run_requests(bundle_source, tmp_path, kwargs, message):
    with pytest.raises(ConfigurationError, match=message):
        await run_extraction(bundle_source, output_dir=tmp_path, **kwargs)


async def test_unusable_model_fails_before_any_output(bundle_source, tmp_path):
    with pytest.raises(ConfigurationError, match="no-such-provider"):
        await run_extraction(
            bundle_source,
            fieldset_id="fs-nda",
            selection=DocumentSelection(corpus_id="corpus-ndas"),
            output_dir=tmp_path / "out",
            config=EngineConfig(model="no-such-provider:model"),
        )
    assert not (tmp_path / "out").exists()

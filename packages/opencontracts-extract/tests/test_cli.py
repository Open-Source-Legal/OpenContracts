from __future__ import annotations

import json
import subprocess
import sys
from functools import partial
from pathlib import Path

import pytest
from fake_opencontracts import API_HOST, TOKEN, FakeOpenContracts

from conftest import BUNDLE_PATH, requires_golden_schema
from oc_extract import cli
from oc_extract.cli import EXIT_ERROR, EXIT_FAILED_CELLS, EXIT_OK, main
from oc_extract.constants import MANIFEST_FILENAME


def run_bundle(tmp_path: Path, *extra: str) -> int:
    return main(
        [
            "run",
            "--bundle",
            str(BUNDLE_PATH),
            "--fieldset",
            "fs-nda",
            "--corpus",
            "corpus-ndas",
            "--output-dir",
            str(tmp_path),
            "--model",
            "test",
            *extra,
        ]
    )


def test_run_prints_one_jsonl_path_per_column(tmp_path, capsys):
    assert run_bundle(tmp_path) == EXIT_OK
    out, err = capsys.readouterr()
    paths = [Path(line) for line in out.splitlines()]
    assert [p.name for p in paths] == [
        "parties.jsonl",
        "effective-date.jsonl",
        "governing-law.jsonl",
        "term-years.jsonl",
        "has-non-solicit.jsonl",
        "signatories.jsonl",
    ]
    for path in paths:
        records = [
            json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
        ]
        assert {r["document_id"] for r in records} == {"doc-acme-globex", "doc-initech"}
        assert all(r["model"] == "test:test" for r in records)
    assert "skipped   Reviewer Notes (manual_entry)" in err
    assert "2 document(s), 6 column file(s)" in err
    assert (tmp_path / MANIFEST_FILENAME).exists()


def test_run_options_reach_the_records(tmp_path, capsys):
    assert (
        run_bundle(tmp_path, "--document", "doc-initech", "--include-llm-log")
        == EXIT_OK
    )
    capsys.readouterr()
    [record] = [
        json.loads(line)
        for line in (tmp_path / "parties.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert record["document_id"] == "doc-initech"
    assert record["llm_call_log"]


def test_strict_mode_reports_failed_cells(tmp_path, capsys):
    bundle = json.loads(BUNDLE_PATH.read_text(encoding="utf-8"))
    bundle["fieldsets"][0]["columns"] = [
        {
            "id": "bad",
            "name": "Fee",
            "query": "What is the fee?",
            "output_type": "Decimal",
        }
    ]
    path = tmp_path / "bundle.json"
    path.write_text(json.dumps(bundle), encoding="utf-8")
    args = [
        "run",
        "--bundle",
        str(path),
        "--fieldset",
        "fs-nda",
        "--corpus",
        "corpus-ndas",
        "--output-dir",
        str(tmp_path / "out"),
        "--model",
        "test",
    ]
    assert main(args) == EXIT_OK
    assert main([*args, "--strict"]) == EXIT_FAILED_CELLS
    assert "invalid_column" in capsys.readouterr().err


def test_extract_selection(tmp_path, capsys):
    args = [
        "run",
        "--bundle",
        str(BUNDLE_PATH),
        "--extract",
        "ex-1",
        "--output-dir",
        str(tmp_path),
        "--model",
        "test",
    ]
    assert main(args) == EXIT_OK
    assert "1 document(s)" in capsys.readouterr().err


@pytest.mark.parametrize(
    "args, message",
    [
        (
            ["--fieldset", "fs-nda", "--output-dir", "x"],
            "--corpus, --document or --extract",
        ),
        (["--corpus", "c", "--output-dir", "x"], "--fieldset is required"),
        (
            ["--extract", "e", "--corpus", "c", "--output-dir", "x"],
            "cannot be combined",
        ),
        (["--extract", "nope", "--output-dir", "x"], "Extract nope not found"),
    ],
)
def test_invalid_requests_exit_with_an_error(args, message, capsys):
    assert (
        main(["run", "--bundle", str(BUNDLE_PATH), "--model", "test", *args])
        == EXIT_ERROR
    )
    assert message in capsys.readouterr().err


def test_exactly_one_source(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("OC_API_URL", "https://contracts.example.com")
    assert run_bundle(tmp_path) == EXIT_ERROR
    assert "exactly one of --api-url or --bundle" in capsys.readouterr().err
    monkeypatch.delenv("OC_API_URL")
    assert main(["fieldset", "--fieldset", "fs-nda"]) == EXIT_ERROR


def test_fieldset_command_describes_columns(capsys):
    assert (
        main(["fieldset", "--bundle", str(BUNDLE_PATH), "--fieldset", "fs-nda"])
        == EXIT_OK
    )
    out = capsys.readouterr().out
    assert "NDA Key Terms (fs-nda)" in out
    assert "  - Parties [list[str]] (extract)" in out
    assert "  - Clause Risk Score [int] (skip: custom_task)" in out
    assert "  - Signatories [list[{name: str, party: str}]] (extract)" in out
    assert "6 extractable column(s)" in out


@requires_golden_schema
def test_api_url_flags_configure_the_graphql_source(
    bundle, tmp_path, capsys, monkeypatch
):
    server = FakeOpenContracts(bundle)
    monkeypatch.setattr(
        cli,
        "OpenContractsGraphQLSource",
        partial(cli.OpenContractsGraphQLSource, http_client=server.client()),
    )
    monkeypatch.setenv("OC_API_TOKEN", TOKEN)
    code = main(
        [
            "run",
            "--api-url",
            f"http://{API_HOST}/graphql",
            "--fieldset",
            "1",
            "--document",
            "1",
            "--output-dir",
            str(tmp_path),
            "--model",
            "test",
            "--no-semantic-search",
        ]
    )
    assert code == EXIT_OK, capsys.readouterr().err
    assert all(
        r.headers["Authorization"] == f"Bearer {TOKEN}"
        for r in server.requests
        if r.url.path == "/graphql/"
    )
    assert "OcExtractSemanticSearch" not in {name for name, _ in server.operations}

    monkeypatch.setenv("OC_AUTH_SCHEME", "KEY")
    assert (
        main(["fieldset", "--api-url", f"http://{API_HOST}", "--fieldset", "1"])
        == EXIT_ERROR
    )
    assert server.requests[-1].headers["Authorization"] == f"KEY {TOKEN}"


def test_module_entry_point_runs_in_a_subprocess(tmp_path):
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "oc_extract",
            "fieldset",
            "--bundle",
            str(BUNDLE_PATH),
            "--fieldset",
            "fs-nda",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == EXIT_OK, completed.stderr
    assert "NDA Key Terms" in completed.stdout

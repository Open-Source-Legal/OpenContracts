"""``oc-extract`` command line.

Examples::

    # every document of a corpus, against a live OpenContracts server
    export OC_API_TOKEN=...            # JWT, API key or automation credential
    oc-extract run --api-url https://contracts.example.com \\
        --fieldset 12 --corpus 4 --output-dir out/

    # the documents of an existing server extract (fieldset comes with it)
    oc-extract run --api-url ... --extract 31 --output-dir out/

    # offline, from a JSON bundle, with no LLM calls (plumbing smoke test)
    oc-extract run --bundle bundle.json --fieldset fs-1 --corpus c-1 \\
        --output-dir out/ --model test

``run`` prints the JSONL paths (one per extracted column) on stdout;
progress and the summary go to stderr.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from oc_extract import __version__
from oc_extract.constants import (
    AUTH_SCHEMES,
    DEFAULT_AUTH_SCHEME,
    DEFAULT_CONCURRENCY,
    DEFAULT_EXTRACT_MODEL,
    DEFAULT_SIMILARITY_TOP_K,
    EXTRACT_AGENT_REQUEST_LIMIT,
    EXTRACT_FULL_TEXT_CHAR_LIMIT,
)
from oc_extract.engine import EngineConfig
from oc_extract.models import ExtractionRecord
from oc_extract.output_types import describe_output_type
from oc_extract.runner import ConfigurationError, plan_columns, run_extraction
from oc_extract.sources import (
    BundleSource,
    DocumentSelection,
    DocumentSource,
    OpenContractsGraphQLSource,
    SourceError,
)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_FAILED_CELLS = 3

ENV_API_URL = "OC_API_URL"
ENV_API_TOKEN = "OC_API_TOKEN"
ENV_AUTH_SCHEME = "OC_AUTH_SCHEME"
ENV_MODEL = "OC_EXTRACT_MODEL"


def _add_source_arguments(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group("source (one of)")
    group.add_argument(
        "--api-url",
        default=os.environ.get(ENV_API_URL),
        help=f"OpenContracts base URL or GraphQL endpoint [${ENV_API_URL}]",
    )
    group.add_argument("--bundle", type=Path, help="Offline JSON bundle instead")
    auth = parser.add_argument_group("authentication")
    auth.add_argument(
        "--token",
        default=os.environ.get(ENV_API_TOKEN),
        help=f"API credential; prefer ${ENV_API_TOKEN} over the flag",
    )
    auth.add_argument(
        "--auth-scheme",
        choices=AUTH_SCHEMES,
        default=os.environ.get(ENV_AUTH_SCHEME, DEFAULT_AUTH_SCHEME),
        help="Bearer (JWT), KEY (API key) or Automation [%(default)s]",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="oc-extract",
        description="Run an OpenContracts fieldset against an OpenContracts-"
        "compatible API and write one JSONL file per field.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("-v", "--verbose", action="count", default=0)
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="Extract a fieldset to JSONL files")
    _add_source_arguments(run)
    target = run.add_argument_group("what to extract")
    target.add_argument("--fieldset", help="Fieldset id (optional with --extract)")
    target.add_argument("--corpus", help="Corpus id: all its documents")
    target.add_argument(
        "--document",
        action="append",
        default=[],
        help="Document id (repeatable); combine with --corpus to scope annotations",
    )
    target.add_argument("--extract", help="Existing extract id: its documents")
    run.add_argument("--output-dir", type=Path, required=True)
    model = run.add_argument_group("model")
    model.add_argument(
        "--model",
        default=os.environ.get(ENV_MODEL, DEFAULT_EXTRACT_MODEL),
        help="pydantic-ai model spec, or 'test' for no LLM calls [%(default)s]",
    )
    model.add_argument("--temperature", type=float)
    model.add_argument("--max-tokens", type=int)
    model.add_argument("--request-limit", type=int, default=EXTRACT_AGENT_REQUEST_LIMIT)
    model.add_argument("--similarity-top-k", type=int, default=DEFAULT_SIMILARITY_TOP_K)
    model.add_argument(
        "--full-text-char-limit",
        type=int,
        default=EXTRACT_FULL_TEXT_CHAR_LIMIT,
        help="Inject the whole text into prompts at or below this size",
    )
    run.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY)
    run.add_argument("--no-semantic-search", action="store_true")
    run.add_argument("--no-grounding", action="store_true")
    run.add_argument(
        "--include-llm-log",
        action="store_true",
        help="Store each cell's full LLM message history in its record",
    )
    run.add_argument(
        "--resume",
        action="store_true",
        help="Keep settled results in --output-dir and run only the rest",
    )
    run.add_argument(
        "--strict",
        action="store_true",
        help=f"Exit {EXIT_FAILED_CELLS} if any cell failed",
    )

    describe = commands.add_parser("fieldset", help="Show a fieldset's columns")
    _add_source_arguments(describe)
    describe.add_argument("--fieldset", required=True)
    return parser


def _source(args: argparse.Namespace) -> DocumentSource:
    if bool(args.api_url) == bool(args.bundle):
        raise ConfigurationError("Pass exactly one of --api-url or --bundle.")
    if args.bundle:
        return BundleSource.from_path(args.bundle)
    return OpenContractsGraphQLSource(
        args.api_url,
        token=args.token,
        auth_scheme=args.auth_scheme,
        semantic_search=not getattr(args, "no_semantic_search", False),
    )


def _progress(record: ExtractionRecord) -> None:
    detail = f" ({record.failure_mode})" if record.failure_mode else ""
    title = record.document_title or record.document_id
    print(
        f"{record.status.value:<9} {record.column_name} <- {title}{detail}",
        file=sys.stderr,
    )


async def _run(args: argparse.Namespace) -> int:
    if args.extract and (args.corpus or args.document):
        raise ConfigurationError(
            "--extract cannot be combined with --corpus/--document."
        )
    selection: DocumentSelection | None = None
    if not args.extract:
        if not (args.corpus or args.document):
            raise ConfigurationError("Pass --corpus, --document or --extract.")
        if not args.fieldset:
            raise ConfigurationError("--fieldset is required without --extract.")
        selection = DocumentSelection(
            corpus_id=args.corpus, document_ids=tuple(args.document)
        )
    config = EngineConfig(
        model=args.model,
        temperature=args.temperature,
        max_tokens=args.max_tokens,
        request_limit=args.request_limit,
        similarity_top_k=args.similarity_top_k,
        full_text_char_limit=args.full_text_char_limit,
        semantic_search=not args.no_semantic_search,
        ground_results=not args.no_grounding,
        include_llm_log=args.include_llm_log,
    )
    async with _source(args) as source:
        result = await run_extraction(
            source,
            output_dir=args.output_dir,
            fieldset_id=args.fieldset,
            selection=selection,
            extract_id=args.extract,
            config=config,
            concurrency=args.concurrency,
            resume=args.resume,
            on_record=_progress,
        )
    for column, reason in result.skipped_columns:
        print(f"skipped   {column.name} ({reason.value})", file=sys.stderr)
    print(
        f"{result.fieldset.name}: {result.document_count} document(s), "
        f"{len(result.files)} column file(s), {result.failed_count} failed cell(s); "
        f"manifest at {result.manifest_path}",
        file=sys.stderr,
    )
    for path in result.files:
        print(path)
    if args.strict and result.failed_count:
        return EXIT_FAILED_CELLS
    return EXIT_OK


async def _describe(args: argparse.Namespace) -> int:
    async with _source(args) as source:
        fieldset = await source.get_fieldset(args.fieldset)
    runnable, skipped = plan_columns(fieldset)
    reasons = {column.id: reason.value for column, reason in skipped}
    print(f"{fieldset.name} ({fieldset.id})")
    for column in fieldset.columns:
        kind = describe_output_type(column)
        state = f"skip: {reasons[column.id]}" if column.id in reasons else "extract"
        print(f"  - {column.name} [{kind}] ({state})")
    print(f"{len(runnable)} extractable column(s)")
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    # Titles and column names can hold characters a Windows console code page
    # cannot encode; escape them rather than crash mid-run.
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(errors="backslashreplace")
    args = _build_parser().parse_args(argv)
    logging.basicConfig(
        level=(logging.WARNING, logging.INFO, logging.DEBUG)[min(args.verbose, 2)],
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    handler = _run if args.command == "run" else _describe
    try:
        return asyncio.run(handler(args))
    except (ConfigurationError, SourceError, ValueError) as exc:
        print(f"oc-extract: error: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

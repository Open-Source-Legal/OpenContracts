"""Package boundaries: a split-out package is imported only at its seam.

OpenContracts depends on packages that were split out of it
(``docs/development/dependency_pinning.md``). Each is reached through a small,
named set of modules — its seam — and everything else uses those modules.
That keeps a package upgrade checked in one place, and keeps the rest of the
codebase on OpenContracts' own types, errors and settings rather than the
library's.

* **Doc Chipper** (``doc_chipper``) does the parsing, conversion,
  thumbnailing and enrichment. Its seam is the adapters in
  ``opencontractserver/pipeline/`` (``docs/pipelines/doc_chipper.md``).
* **Tabula Razer** (``oc_extract``) is the fieldset extraction engine. Its
  seam is the extraction task and its helpers, plus one re-exporting module
  for each general-purpose helper the server shares with the engine
  (``docs/extract_and_retrieval/standalone_extraction.md``).
* **Contract Data Model** (``contract_data_model``) declares the JSON
  representations of the data model. Its seam is the two modules of
  ``opencontractserver/types/`` that re-export it.

Single source of truth for the scanner and the boundaries. Enforced by
``opencontractserver/tests/architecture/test_package_boundaries.py`` (pytest
and ``manage.py test``). There is no Django system check: the scan reads every
module under the scan roots. The module is pure Python so a pre-commit hook or
management command can reuse it.

Tests are out of scope: they may build a package's inputs and compare with its
output directly.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

# This file lives at ``<repo-root>/opencontractserver/shared/``.
REPO_ROOT: Path = Path(__file__).resolve().parents[2]
SCAN_ROOTS: tuple[Path, ...] = (
    REPO_ROOT / "opencontractserver",
    REPO_ROOT / "config",
    REPO_ROOT / "scripts",
)
TESTS_ROOT: Path = REPO_ROOT / "opencontractserver" / "tests"


@dataclass(frozen=True)
class PackageBoundary:
    """Where one split-out package may be imported."""

    # The import name, e.g. ``doc_chipper``.
    package: str
    # What a module outside the seam should use instead; ends a violation.
    use_instead: str
    # Directories whose modules may all import the package, relative to the
    # repository root.
    seam_dirs: tuple[str, ...] = ()
    # Single modules that may import it, each with the reason. Paths are
    # relative to the repository root.
    seam_files: Mapping[str, str] = field(default_factory=dict)

    def allows(self, path: Path) -> bool:
        relative = path.relative_to(REPO_ROOT).as_posix()
        return relative in self.seam_files or any(
            relative.startswith(f"{directory}/") for directory in self.seam_dirs
        )


DOC_CHIPPER = PackageBoundary(
    package="doc_chipper",
    use_instead=(
        "go through the pipeline component (an adapter in "
        "opencontractserver/pipeline/, or a helper it exposes)"
    ),
    seam_dirs=("opencontractserver/pipeline",),
    seam_files={
        "scripts/remote_ingest/parsers.py": (
            "records the Doc Chipper release in a parser's implementation "
            "identity, so a library upgrade invalidates the worker's checkpoints"
        ),
    },
)

OC_EXTRACT = PackageBoundary(
    package="oc_extract",
    use_instead=(
        "import the helper from the server module that re-exports it (see "
        "docs/extract_and_retrieval/standalone_extraction.md)"
    ),
    seam_files={
        # The extraction seam: running the engine and storing what it returns.
        "opencontractserver/tasks/data_extract_tasks.py": (
            "runs the engine for a Datacell and records its outcome"
        ),
        "opencontractserver/extracts/services/cell_document.py": (
            "builds the engine's document index from the database"
        ),
        "opencontractserver/utils/extraction_grounding.py": (
            "persists the engine's grounded spans as annotations"
        ),
        # One re-exporting module per helper the server shares with the engine.
        "opencontractserver/constants/extraction.py": (
            "re-exports DEFAULT_EXTRACT_MODEL, so server and engine default "
            "to the same model"
        ),
        "opencontractserver/constants/llm.py": (
            "re-exports the structured-output budget and the failure-mode "
            "vocabulary the server's agents share with the engine"
        ),
        "opencontractserver/llms/model_factory.py": (
            "wraps requires_responses_api, the rule for OpenAI model families "
            "that only take function tools on the Responses API"
        ),
        "opencontractserver/utils/llm.py": "re-exports is_anthropic_model",
        "opencontractserver/utils/prompt_sanitization.py": (
            "re-exports the untrusted-content fence and the notice that "
            "accompanies it"
        ),
        "opencontractserver/utils/etl.py": (
            "exposes the engine's parse_output_type as parse_model_or_primitive, "
            "the documented helper for custom extractors"
        ),
    },
)

CONTRACT_DATA_MODEL = PackageBoundary(
    package="contract_data_model",
    use_instead=(
        "import the type from opencontractserver.types.dicts, or the enum "
        "from opencontractserver.types.enums"
    ),
    seam_files={
        "opencontractserver/types/dicts.py": (
            "re-exports the TypedDicts, so the rest of the server names one "
            "module whichever package declares a type"
        ),
        "opencontractserver/types/enums.py": (
            "re-exports LabelType and ContentModality beside the enums the "
            "server declares itself"
        ),
    },
)

BOUNDARIES: tuple[PackageBoundary, ...] = (
    DOC_CHIPPER,
    OC_EXTRACT,
    CONTRACT_DATA_MODEL,
)


def scan_imports(source: str, package: str) -> list[int]:
    """Line numbers of every ``import <package>`` / ``from <package>…``.

    Function-local imports count: the dependency is the same wherever the
    statement sits.
    """
    lines = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            modules = [node.module or ""]
        else:
            continue
        if any(m == package or m.startswith(f"{package}.") for m in modules):
            lines.add(node.lineno)
    return sorted(lines)


def iter_importing_modules(
    boundary: PackageBoundary,
) -> Iterator[tuple[Path, list[int]]]:
    """Yield ``(path, lines)`` for each non-test module importing the package."""
    for root in SCAN_ROOTS:
        for path in sorted(root.rglob("*.py")):
            if TESTS_ROOT in path.parents:
                continue
            source = path.read_text(encoding="utf-8")
            # Lossless pre-filter: an import statement names the package.
            if boundary.package not in source:
                continue
            lines = scan_imports(source, boundary.package)
            if lines:
                yield path, lines


def audit_imports(boundary: PackageBoundary) -> list[tuple[Path, int]]:
    """Return ``(path, line)`` for each import outside the boundary's seam."""
    return [
        (path, line)
        for path, lines in iter_importing_modules(boundary)
        if not boundary.allows(path)
        for line in lines
    ]


def format_violation(boundary: PackageBoundary, path: Path, lineno: int) -> str:
    """One copy-pasteable line per hit, with the fix inline."""
    return (
        f"{path.relative_to(REPO_ROOT).as_posix()}:{lineno} imports "
        f"`{boundary.package}` outside its seam — {boundary.use_instead}. If "
        "this module must name the package itself, add it to the boundary's "
        "seam_files in opencontractserver/shared/package_boundary_audit.py "
        "with the reason."
    )

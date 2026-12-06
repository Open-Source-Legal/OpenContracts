"""Doc Chipper boundary: only the pipeline adapters import ``doc_chipper``.

Doc Chipper (``docs/pipelines/doc_chipper.md``) does the parsing, conversion,
thumbnailing and enrichment; OpenContracts reaches it through the adapters in
``opencontractserver/pipeline/``. Keeping every import behind that seam means
a Doc Chipper upgrade is checked in one place, and the rest of the codebase
depends on OpenContracts' own types, errors and settings rather than the
library's.

Single source of truth for the scanner. Enforced by
``opencontractserver/tests/architecture/test_doc_chipper_boundary.py``
(pytest and ``manage.py test``). There is no Django system check: the scan
reads every module under the scan roots. The module is pure Python so a
pre-commit hook or management command can reuse it.

Tests are out of scope: they may build Doc Chipper inputs and compare with its
output directly.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

PACKAGE = "doc_chipper"

# This file lives at ``<repo-root>/opencontractserver/shared/``.
REPO_ROOT: Path = Path(__file__).resolve().parents[2]
SCAN_ROOTS: tuple[Path, ...] = (
    REPO_ROOT / "opencontractserver",
    REPO_ROOT / "config",
    REPO_ROOT / "scripts",
)
# Every module below this directory may import Doc Chipper.
ADAPTER_ROOT: Path = REPO_ROOT / "opencontractserver" / "pipeline"
TESTS_ROOT: Path = REPO_ROOT / "opencontractserver" / "tests"

# Modules outside ``ADAPTER_ROOT`` that may import Doc Chipper, each with the
# reason. Paths are relative to the repository root.
ALLOWED_FILES: dict[str, str] = {
    "scripts/remote_ingest/parsers.py": (
        "records the Doc Chipper release in a parser's implementation "
        "identity, so a library upgrade invalidates the worker's checkpoints"
    ),
}


def scan_imports(source: str) -> list[int]:
    """Line numbers of every ``import doc_chipper`` / ``from doc_chipper…``.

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
        if any(m == PACKAGE or m.startswith(f"{PACKAGE}.") for m in modules):
            lines.add(node.lineno)
    return sorted(lines)


def iter_importing_modules() -> Iterator[tuple[Path, list[int]]]:
    """Yield ``(path, lines)`` for each non-test module importing Doc Chipper."""
    for root in SCAN_ROOTS:
        for path in sorted(root.rglob("*.py")):
            if TESTS_ROOT in path.parents:
                continue
            try:
                source = path.read_text(encoding="utf-8")
            except OSError:
                # Unreadable file — out of scope rather than a failed audit.
                continue
            # Lossless pre-filter: an import statement names the package.
            if PACKAGE not in source:
                continue
            lines = scan_imports(source)
            if lines:
                yield path, lines


def is_allowed(path: Path) -> bool:
    if ADAPTER_ROOT in path.parents:
        return True
    return path.relative_to(REPO_ROOT).as_posix() in ALLOWED_FILES


def audit_imports() -> list[tuple[Path, int]]:
    """Return ``(path, line)`` for each import outside the boundary."""
    return [
        (path, line)
        for path, lines in iter_importing_modules()
        if not is_allowed(path)
        for line in lines
    ]


def format_violation(path: Path, lineno: int) -> str:
    """One copy-pasteable line per hit, with the fix inline."""
    try:
        shown: Path | str = path.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        shown = path
    return (
        f"{shown}:{lineno} imports `{PACKAGE}` outside "
        "opencontractserver/pipeline/ — go through the pipeline component "
        "(an adapter in pipeline/, or a helper it exposes) instead. If this "
        "module must name the library itself, add it to ALLOWED_FILES in "
        "opencontractserver/shared/doc_chipper_boundary_audit.py with the "
        "reason."
    )

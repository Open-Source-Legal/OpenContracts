"""The authorization package has no import cycles, so its imports are where one looks."""

import ast
import subprocess
import sys

import pytest

from opencontractserver.shared.architecture_audit import GRAPHQL_DIR

PACKAGE = GRAPHQL_DIR.parents[1] / "opencontractserver/shared/services/authorization"

# The tools of agents import the scope of a run from this package.
ALLOWED = {"opencontractserver.llms.tools.tool_registry"}


def hidden_imports(source):
    """Modules that are imported inside a function."""
    for function in ast.walk(ast.parse(source)):
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(function):
                if isinstance(node, ast.ImportFrom):
                    yield node.lineno, "." * node.level + (node.module or "")
                elif isinstance(node, ast.Import):
                    yield from ((node.lineno, alias.name) for alias in node.names)


def test_imports_are_at_the_top():
    """No model imports this package, so it can import models like any other module."""
    paths = sorted(PACKAGE.glob("*.py"))
    assert len(paths) > 10
    hits = {
        path.name: found
        for path in paths
        if (
            found := [
                (line, module)
                for line, module in hidden_imports(path.read_text(encoding="utf-8"))
                if module not in ALLOWED
            ]
        )
    }
    assert not hits, f"Import these at the top of the file: {hits}"


# Each module in turn is the first that something asks for once the models are loaded.
EACH_FIRST = """
import importlib, sys
import django
from django.apps import AppConfig

create = AppConfig.create

def without_ready(entry):
    config = create(entry)
    config.ready = lambda: None  # It would import most of the application.
    return config

AppConfig.create = without_ready
django.setup()
before = set(sys.modules)
for name in sys.argv[1:]:
    importlib.import_module(name)
    for new in set(sys.modules) - before:
        if new.startswith(("opencontractserver.", "config.")):
            del sys.modules[new]
            package, _, module = new.rpartition(".")
            if package in sys.modules:
                vars(sys.modules[package]).pop(module, None)
"""


def test_each_module_can_be_imported_first():
    """A cycle that leads through another package shows only then."""
    package = "opencontractserver.shared.services.authorization"
    modules = [f"{package}.{path.stem}" for path in sorted(PACKAGE.glob("[!_]*.py"))]
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            EACH_FIRST,
            "opencontractserver.shared.grant_cache",
            "opencontractserver.utils.permissioning",
            *modules,
        ],
        cwd=PACKAGE.parents[3],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr[-3000:]


@pytest.mark.parametrize(
    "source",
    [
        "def f():\n    from .standard import readable",
        "def f():\n    import json",
        "async def f():\n    def g():\n        from a.b import c",
    ],
)
def test_the_guard_sees(source):
    assert list(hidden_imports(source))

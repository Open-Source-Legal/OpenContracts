"""What it takes for a document to be in a corpus now is said once: ``is_live``."""

import ast
from pathlib import Path

import config
import opencontractserver

ROOTS = [Path(package.__path__[0]) for package in (opencontractserver, config)]
OWNER = "opencontractserver/shared/QuerySets.py"
# The database constraint is part of the migrations, so it is spelled out.
CONSTRAINT = "opencontractserver/documents/models.py"
FLAGS = {"is_current": True, "is_deleted": False}
# These write a path. The others look one up.
WRITERS = {"create", "DocumentPath"}


def copies(source):
    """The lines that restate the two flags in one condition."""
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        if getattr(node.func, "attr", getattr(node.func, "id", None)) in WRITERS:
            continue
        found = {
            keyword.arg.rpartition("__")[2]
            for keyword in node.keywords
            if keyword.arg
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value is FLAGS.get(keyword.arg.rpartition("__")[2])
        }
        if found == set(FLAGS):
            yield node.lineno


def test_nothing_else_spells_out_what_a_live_path_is():
    found = [
        f"{name}:{line}"
        for root in ROOTS
        for path in sorted(root.rglob("*.py"))
        if not {"tests", "migrations"} & set(path.relative_to(root).parts)
        and (name := path.relative_to(root.parent).as_posix()) != OWNER
        for line in copies(path.read_text(encoding="utf-8"))
    ]
    allowed = [place for place in found if place.startswith(f"{CONSTRAINT}:")]
    assert len(allowed) == 1, allowed
    assert found == allowed, (
        "Use DocumentPath.objects.live(...), or is_live('path_records__') in a "
        f"lookup from another model: {sorted(set(found) - set(allowed))}"
    )


def test_guard_sees_direct_and_joined_copies():
    assert list(copies("paths.filter(is_current=True, is_deleted=False)")) == [1]
    assert list(copies("Q(a__is_current=True, x=1, a__is_deleted=False)")) == [1]
    assert not list(copies("paths.filter(is_current=True, is_deleted=True)"))
    assert not list(copies("DocumentPath(is_current=True, is_deleted=False)"))

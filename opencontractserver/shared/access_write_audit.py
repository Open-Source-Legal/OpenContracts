"""Find writes that leave out a question about access.

Three things are easy to leave out, because the code works without them:

- ``update_waivers``: a call that puts a new version in the place of a document whoever
  that belongs to.
- ``public_flag_writes``: code that sets ``is_public`` by hand. ``set_public`` in
  ``access_events.py`` also leaves an entry in the audit trail.
- ``cells_of_any_kind``: a query for ``Datacell`` that does not say whether it is about the
  cells of an extract or about metadata, which has none.

``opencontractserver/tests/architecture/test_access_writes.py`` lists the ones that are
meant, and why. Pure Python, no Django imports.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator

from opencontractserver.shared.architecture_audit import (
    _called,
    _functions,
    _manager_chain,
)

Found = Iterator[tuple[int, str, str]]

# Each of these arguments leaves out the check unless it has this value.
_CHECKED_WITH: dict[str, bool] = {"require_update": True, "whoever_wrote_it": False}

_FLAG = "is_public"
_WRITES: frozenset[str] = frozenset(
    {"create", "update", "get_or_create", "update_or_create"}
)

# The names of ``Datacell`` on the rows it points at.
_CELLS_OF: frozenset[str] = frozenset(
    {"extracted_datacells", "referencing_cells", "approved_cells", "rejected_cells"}
)


def _in_functions(source: str) -> Iterator[tuple[ast.AST, str]]:
    """Every node, with the name of the function it is in."""
    tree = ast.parse(source)
    functions = _functions(tree)
    for node in ast.walk(tree):
        yield node, getattr(functions.get(node), "name", "the module")


def _named_values(node: ast.AST) -> Iterator[tuple[str, ast.expr]]:
    """``a`` with its value, for both ``f(a=1)`` and ``{"a": 1}``."""
    if isinstance(node, ast.Call):
        for keyword in node.keywords:
            if keyword.arg:
                yield keyword.arg, keyword.value
    elif isinstance(node, ast.Dict):
        for key, value in zip(node.keys, node.values):
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                yield key.value, value


def update_waivers(source: str) -> Found:
    """Yield ``(lineno, function, argument)`` where a check may be left out.

    A value that is worked out counts too. Whether it waives the check is for a reader.
    """
    for node, function in _in_functions(source):
        for name, value in _named_values(node):
            if name in _CHECKED_WITH and not (
                isinstance(value, ast.Constant) and value.value is _CHECKED_WITH[name]
            ):
                yield value.lineno, function, name


def _writes_rows(call: ast.Call) -> bool:
    """A constructor makes a row. ``Q`` does not, nor does a GraphQL type."""
    name = _called(call) or ""
    return name.removeprefix("a") in _WRITES or (
        name[:1].isupper() and name != "Q" and not name.endswith("Type")
    )


def _sets_the_flag(call: ast.Call) -> bool:
    """``create(is_public=…)``, also in ``defaults={…}`` or ``**{…}``."""
    values = [keyword.value for keyword in call.keywords]
    given = [call, *(value for value in values if isinstance(value, ast.Dict))]
    return any(name == _FLAG for node in given for name, _ in _named_values(node))


def _names_the_flag(node: ast.AST) -> bool:
    return any(
        isinstance(inner, ast.Constant) and inner.value == _FLAG
        for inner in ast.walk(node)
    )


def public_flag_writes(source: str) -> Found:
    """Yield ``(lineno, function, how)`` for each write of ``is_public`` by hand.

    A constructor counts as a write. A call that hands the flag on to another function
    does not, because that function is scanned as well. Not seen are a dictionary that is
    put together beforehand and an attribute whose name is a variable.
    """
    for node, function in _in_functions(source):
        if isinstance(node, ast.Attribute):
            if node.attr == _FLAG and isinstance(node.ctx, ast.Store):
                yield node.lineno, function, "assignment"
        elif isinstance(node, ast.Call):
            name = _called(node) or ""
            in_a_list = name in {"setattr", "bulk_update", "abulk_update"}
            values = [*node.args[1:], *(keyword.value for keyword in node.keywords)]
            if in_a_list and any(map(_names_the_flag, values)):
                yield node.lineno, function, name
            elif _writes_rows(node) and _sets_the_flag(node):
                yield node.lineno, function, name


def cells_of_any_kind(source: str) -> Found:
    """Yield ``(lineno, function, how)`` for each query of cells that ignores ``extract``.

    ``Datacell`` holds the results of an extract, which can be private, and the metadata
    of a document, which is shown with it.
    """
    continued = set()
    for node, function in _in_functions(source):
        if not isinstance(node, (ast.Call, ast.Attribute)):
            continue
        if isinstance(node, ast.Attribute):
            if node.attr in _CELLS_OF:
                yield node.lineno, function, node.attr
            continue
        model, chain = _manager_chain(node)  # The outermost call comes first.
        if model != "Datacell" or node in continued:
            continue
        continued.update(chain)
        names = {
            name
            for call in chain
            for inner in ast.walk(call)
            for name, _ in _named_values(inner)
        }
        if _called(chain[-1]) != "none" and not any(
            name.partition("__")[0] in {"extract", "extract_id"} for name in names
        ):
            yield node.lineno, function, "Datacell"

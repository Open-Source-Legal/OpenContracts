"""Turn a column's ``output_type`` string into a Python type for the agent.

The server's ``opencontractserver/utils/etl.py::parse_model_or_primitive`` is
this parser. It accepts:

* a primitive name: ``str``, ``int``, ``float``, ``bool``;
* a model definition, one ``name: type`` field per line (``class`` lines and
  other lines containing parentheses are ignored, defaults are rejected).

It additionally accepts ``list[<primitive>]`` both at the top level and as a
model field type, which the server's frontend already offers as an example.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Optional, get_origin

from pydantic import TypeAdapter, create_model

from oc_extract.models import Column

PRIMITIVE_TYPES: dict[str, type] = {
    "str": str,
    "int": int,
    "float": float,
    "bool": bool,
}

_LIST_TYPE_RE = re.compile(r"^(?:list|List)\[\s*(\w+)\s*\]$")


class OutputTypeError(ValueError):
    """The column's ``output_type`` cannot be parsed."""


def _parse_field_type(type_str: str) -> Any:
    type_str = type_str.strip()
    if type_str in PRIMITIVE_TYPES:
        return PRIMITIVE_TYPES[type_str]
    match = _LIST_TYPE_RE.match(type_str)
    if match and match.group(1) in PRIMITIVE_TYPES:
        return list[PRIMITIVE_TYPES[match.group(1)]]  # type: ignore[misc]
    raise OutputTypeError(f"Unsupported type '{type_str}'")


def _model_name(spec: str) -> str:
    # Deterministic, so the JSON schema the model sees is stable across runs.
    return "ExtractedValue_" + hashlib.sha256(spec.encode()).hexdigest()[:12]


def _model_fields(spec: str) -> dict[str, Any]:
    # Error wording is the server's established contract (pinned by
    # opencontractserver/tests/test_etl_utils.py); keep it verbatim.
    fields: dict[str, Any] = {}
    for line_no, raw_line in enumerate(spec.split("\n"), start=1):
        line = raw_line.strip()
        if not line or line.startswith("class") or "(" in line or ")" in line:
            continue
        if "=" in line:
            raise OutputTypeError("We don't support default values, sorry.")
        if ":" not in line:
            raise OutputTypeError("Every property needs to be typed!")
        parts = line.split(":")
        if len(parts) != 2:
            raise OutputTypeError(f"There is an error in line {line_no} of your model")
        name, type_str = parts[0].strip(), parts[1].strip()
        if not name.isidentifier():
            raise OutputTypeError(f"Invalid field name '{name}' in line {line_no}")
        try:
            fields[name] = (_parse_field_type(type_str), ...)
        except OutputTypeError as exc:
            raise OutputTypeError(f"{exc} for field '{name}'") from exc
    if not fields:
        raise OutputTypeError("The model definition has no fields")
    return fields


def parse_output_type(spec: str) -> Any:
    """Parse ``spec`` into a primitive, ``list[...]`` or a pydantic model.

    Raises:
        OutputTypeError: a ``ValueError`` describing what is wrong.
    """
    stripped = (spec or "").strip()
    if not stripped:
        raise OutputTypeError("output_type is empty")
    try:
        return _parse_field_type(stripped)
    except OutputTypeError:
        pass
    if ":" not in stripped:
        raise OutputTypeError(f"Invalid model or primitive type: {stripped}")
    try:
        fields = _model_fields(spec)
    except OutputTypeError as exc:
        raise OutputTypeError(
            f"Failed to parse model from value due to error: {exc}"
        ) from exc
    return create_model(_model_name(stripped), **fields)


def describe_output_type(column: Column) -> str:
    """One-line summary of a column's type, e.g. ``list[{name: str, party: str}]``."""
    spec = column.output_type.strip()
    if ":" in spec:
        fields = [
            " ".join(line.split())
            for line in spec.splitlines()
            if ":" in line and not line.strip().startswith("class")
        ]
        spec = "{" + ", ".join(fields) + "}"
    if column.extract_is_list and not _LIST_TYPE_RE.match(spec):
        spec = f"list[{spec}]"
    return spec


def resolve_target_type(column: Column) -> Any:
    """The type the agent must produce for ``column`` (list-wrapped if asked)."""
    target = parse_output_type(column.output_type)
    if column.extract_is_list and get_origin(target) is not list:
        target = list[target]  # type: ignore[valid-type]
    return target


def to_jsonable(value: Any, target: Any) -> Any:
    """Serialise an agent result of type ``Optional[target]`` to JSON data."""
    return TypeAdapter(Optional[target]).dump_python(value, mode="json")

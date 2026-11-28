from __future__ import annotations

from typing import get_args, get_origin

import pytest
from pydantic import BaseModel

from oc_extract.models import Column
from oc_extract.output_types import (
    OutputTypeError,
    describe_output_type,
    parse_output_type,
    resolve_target_type,
    to_jsonable,
)


@pytest.mark.parametrize(
    "spec, expected", [("str", str), ("int", int), ("float", float), ("bool", bool)]
)
def test_primitives(spec, expected):
    assert parse_output_type(spec) is expected


def test_top_level_list_of_primitive():
    parsed = parse_output_type("list[str]")
    assert get_origin(parsed) is list and get_args(parsed) == (str,)


def test_model_definition_with_class_line_and_list_field():
    model = parse_output_type(
        "class Party(BaseModel):\n    name: str\n    aliases: list[str]\n    share: float\n"
    )
    assert issubclass(model, BaseModel)
    instance = model(name="Acme", aliases=["Acme Corp"], share=0.5)
    assert instance.model_dump() == {
        "name": "Acme",
        "aliases": ["Acme Corp"],
        "share": 0.5,
    }


def test_model_name_is_deterministic_for_stable_schemas():
    spec = "name: str\nrole: str"
    assert parse_output_type(spec).__name__ == parse_output_type(spec).__name__


@pytest.mark.parametrize(
    "spec, message",
    [
        ("", "output_type is empty"),
        ("invalid", "Invalid model or primitive type: invalid"),
        ("name: str\nage: int = 25", "We don't support default values, sorry."),
        ("name: str\nage\nemail: str", "Every property needs to be typed!"),
        ("name: str\nage: int: 25", "There is an error in line 2 of your model"),
        ("name: Decimal", "Unsupported type 'Decimal' for field 'name'"),
        ("not valid: str", "Invalid field name 'not valid' in line 1"),
        ("class Empty(BaseModel):", "The model definition has no fields"),
    ],
)
def test_rejects_unsupported_specs(spec, message):
    # The wording is the server's contract (opencontractserver/tests/test_etl_utils.py).
    with pytest.raises(OutputTypeError) as raised:
        parse_output_type(spec)
    assert message in str(raised.value)
    assert isinstance(raised.value, ValueError)
    if ":" in spec:
        assert str(raised.value).startswith(
            "Failed to parse model from value due to error: "
        )


def test_extract_is_list_wraps_once():
    wrapped = resolve_target_type(
        Column(id="c", name="c", query="q", output_type="int", extract_is_list=True)
    )
    assert get_origin(wrapped) is list and get_args(wrapped) == (int,)
    already = resolve_target_type(
        Column(
            id="c", name="c", query="q", output_type="list[int]", extract_is_list=True
        )
    )
    assert get_args(already) == (int,)


def test_to_jsonable_handles_models_lists_and_none():
    model = parse_output_type("name: str\nparty: str")
    target = list[model]
    value = [model(name="Jane Roe", party="Acme")]
    assert to_jsonable(value, target) == [{"name": "Jane Roe", "party": "Acme"}]
    assert to_jsonable(None, target) is None
    assert to_jsonable(False, bool) is False


@pytest.mark.parametrize(
    "output_type, is_list, expected",
    [
        ("str", False, "str"),
        ("int", True, "list[int]"),
        ("list[str]", True, "list[str]"),
        (
            "class Party(BaseModel):\n  name:  str\n  role: str",
            True,
            "list[{name: str, role: str}]",
        ),
    ],
)
def test_describe_output_type(output_type, is_list, expected):
    column = Column(
        id="c", name="c", query="q", output_type=output_type, extract_is_list=is_list
    )
    assert describe_output_type(column) == expected

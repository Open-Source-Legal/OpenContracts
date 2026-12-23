"""SQL functions the lite SQLite backend registers on every connection."""

from __future__ import annotations

import json
import math
import re
from functools import lru_cache
from typing import Any

import numpy as np

from opencontractserver.shared.db_portability import decode_vector


def cosine_distance(left, right) -> float | None:
    """Cosine distance in [0, 2]; NULL for a missing, mismatched or zero vector.

    pgvector returns NaN for a zero norm. Callers drop those rows with a
    ``<= 2.0`` filter, which NULL fails as well.
    """
    a, b = decode_vector(left), decode_vector(right)
    if a is None or b is None or a.shape != b.shape:
        return None
    denominator = float(np.linalg.norm(a)) * float(np.linalg.norm(b))
    if denominator == 0.0 or math.isnan(denominator):
        return None
    return 1.0 - float(a @ b) / denominator


def vector_norm(value) -> float | None:
    """Euclidean norm, mirroring pgvector's ``vector_norm``."""
    array = decode_vector(value)
    return None if array is None else float(np.linalg.norm(array))


@lru_cache(maxsize=256)
def _like_regex(pattern: str, escape: str | None) -> re.Pattern[str]:
    parts = []
    characters = iter(pattern)
    for character in characters:
        if character == escape:
            parts.append(re.escape(next(characters, "")))
        elif character == "%":
            parts.append(".*")
        elif character == "_":
            parts.append(".")
        else:
            parts.append(re.escape(character))
    return re.compile("".join(parts), re.IGNORECASE | re.DOTALL)


def like(pattern, value, escape=None) -> bool | None:
    """``value LIKE pattern [ESCAPE escape]``, ignoring case in every script.

    SQLite's own LIKE folds the case of ASCII letters only, so ``__icontains``
    would not find "Économie" when asked for "économie".
    """
    if pattern is None or value is None:
        return None
    return bool(_like_regex(str(pattern), escape).fullmatch(str(value)))


def _contains(container: Any, item: Any) -> bool:
    if isinstance(container, dict):
        return isinstance(item, dict) and all(
            key in container and _contains(container[key], value)
            for key, value in item.items()
        )
    if isinstance(container, list):
        return isinstance(item, list) and all(
            any(_contains(member, wanted) for member in container) for wanted in item
        )
    # Python takes True for 1; JSON does not.
    return isinstance(container, bool) == isinstance(item, bool) and container == item


def json_contains(target, candidate) -> bool | None:
    """PostgreSQL's ``target @> candidate`` for two JSON documents."""
    if target is None or candidate is None:
        return None
    container, item = json.loads(target), json.loads(candidate)
    if isinstance(container, list) and not isinstance(item, (dict, list)):
        item = [item]  # an array contains its own scalar members
    return _contains(container, item)


def register_functions(connection) -> None:
    """Register them on a raw ``sqlite3`` connection."""
    connection.create_function(
        "oc_cosine_distance", 2, cosine_distance, deterministic=True
    )
    connection.create_function("oc_vector_norm", 1, vector_norm, deterministic=True)
    # What Django calls for a JSONField's ``contains`` and ``contained_by``.
    connection.create_function("JSON_CONTAINS", 2, json_contains, deterministic=True)
    # SQLite calls these for the LIKE operator, in place of its own.
    connection.create_function("like", 2, like, deterministic=True)
    connection.create_function("like", 3, like, deterministic=True)

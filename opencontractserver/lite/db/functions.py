"""SQL functions the lite SQLite backend registers on every connection."""

from __future__ import annotations

import math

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


def register_functions(connection) -> None:
    """Register the vector functions on a raw ``sqlite3`` connection."""
    connection.create_function(
        "oc_cosine_distance", 2, cosine_distance, deterministic=True
    )
    connection.create_function("oc_vector_norm", 1, vector_norm, deterministic=True)

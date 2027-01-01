"""Compare what a scan finds with the list of places that were read and are meant."""

from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path

from opencontractserver.shared.architecture_audit import GRAPHQL_DIR

ROOT = GRAPHQL_DIR.parents[1]


def assert_only(
    listed: Mapping[str, Sequence[str]],
    paths: Iterable[Path],
    scan: Callable[[str], Iterable[tuple[int, str, str]]],
    advice: str,
) -> None:
    """``scan`` finds what is ``listed`` as ``{"file::function": [what, …]}``, no more and
    no less. A place that is gone has to leave the list, or it would cover a new one."""
    found: Counter[tuple[str, str]] = Counter()
    lines = defaultdict(list)
    for path in paths:
        where = path.relative_to(ROOT).as_posix()
        for line, function, what in scan(path.read_text(encoding="utf-8")):
            found[f"{where}::{function}", what] += 1
            lines[f"{where}::{function}", what].append(f"{where}:{line}")
    known = Counter((where, what) for where, whats in listed.items() for what in whats)
    new = [
        f"{what} at {' or '.join(lines[where, what])}" for where, what in found - known
    ]
    assert not new, f"{advice}: {new}"
    assert not known - found, f"Take these out of the list: {list(known - found)}"

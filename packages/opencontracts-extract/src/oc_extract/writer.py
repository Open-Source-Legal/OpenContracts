"""One JSONL file per column, written as cells complete.

Each line is an :class:`~oc_extract.models.ExtractionRecord`. Files are
flushed after every line so an interrupted run loses nothing, and
``resume=True`` keeps settled lines (``completed`` / ``not_found``), drops
failed ones and reports which cells still need running.
"""

from __future__ import annotations

import json
import logging
import re
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import IO

from oc_extract.constants import (
    JSONL_SUFFIX,
    MAX_FILENAME_SLUG_CHARS,
    RESERVED_NAME_SUFFIX,
    WINDOWS_RESERVED_NAMES,
)
from oc_extract.models import (
    SETTLED_STATUSES,
    Column,
    ExtractionRecord,
    ExtractionStatus,
)

logger = logging.getLogger(__name__)

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def slugify(value: str) -> str:
    """Lowercase ASCII slug safe as a file name on Linux, macOS and Windows."""
    slug = _SLUG_RE.sub("-", value.lower()).strip("-")
    slug = slug[:MAX_FILENAME_SLUG_CHARS].rstrip("-")
    if slug in WINDOWS_RESERVED_NAMES:
        slug += RESERVED_NAME_SUFFIX
    return slug


def column_filenames(columns: Sequence[Column]) -> dict[str, str]:
    """Unique ``column_id -> file name``, derived from the column names."""
    names: dict[str, str] = {}
    taken: set[str] = set()
    for position, column in enumerate(columns, start=1):
        base = slugify(column.name) or f"column-{position}"
        candidate, suffix = base, 2
        while candidate in taken:
            candidate, suffix = f"{base}-{suffix}", suffix + 1
        taken.add(candidate)
        names[column.id] = candidate + JSONL_SUFFIX
    return names


class JsonlWriters:
    """Append-only JSONL writers keyed by column id."""

    def __init__(
        self, output_dir: Path, columns: Sequence[Column], *, resume: bool = False
    ) -> None:
        output_dir.mkdir(parents=True, exist_ok=True)
        self.paths = {
            column_id: output_dir / name
            for column_id, name in column_filenames(columns).items()
        }
        self.counts: dict[str, Counter[str]] = {c.id: Counter() for c in columns}
        self._settled: set[tuple[str, str]] = set()
        self._handles: dict[str, IO[str]] = {}
        for column in columns:
            path = self.paths[column.id]
            kept = self._settled_lines(path, column.id) if resume else []
            # ``newline="\n"`` keeps LF line endings on Windows too.
            handle = path.open("w", encoding="utf-8", newline="\n")
            handle.writelines(kept)
            handle.flush()
            self._handles[column.id] = handle

    def _settled_lines(self, path: Path, column_id: str) -> list[str]:
        if not path.exists():
            return []
        kept: list[str] = []
        for line_no, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        ):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
                status = ExtractionStatus(record["status"])
                document_id = record["document_id"]
            except (ValueError, KeyError, TypeError):
                # A torn final line from an interrupted run, most likely.
                logger.warning("Dropping unreadable line %d of %s", line_no, path)
                continue
            if record.get("column_id") != column_id or status not in SETTLED_STATUSES:
                continue
            if (column_id, document_id) in self._settled:
                continue
            self._settled.add((column_id, document_id))
            self.counts[column_id][status.value] += 1
            kept.append(line + "\n")
        return kept

    def is_settled(self, column_id: str, document_id: str) -> bool:
        return (column_id, document_id) in self._settled

    def write(self, record: ExtractionRecord) -> None:
        handle = self._handles[record.column_id]
        handle.write(record.model_dump_json() + "\n")
        handle.flush()
        self.counts[record.column_id][record.status.value] += 1
        if record.status in SETTLED_STATUSES:
            self._settled.add((record.column_id, record.document_id))

    def close(self) -> None:
        for handle in self._handles.values():
            handle.close()
        self._handles.clear()

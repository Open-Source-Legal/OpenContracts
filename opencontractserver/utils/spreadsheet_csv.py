"""Open the CSV sidecars of a ZIP import, which people export from spreadsheets."""

from __future__ import annotations

import csv
from collections import Counter
from collections.abc import Sequence
from io import StringIO


class CsvHeaderError(ValueError):
    """The header row cannot be mapped to columns; the message is for the user."""


def open_spreadsheet_csv(
    content: str, columns: Sequence[str]
) -> tuple[csv.DictReader, dict[str, str]]:
    """Return a row reader, and the header as written for each of ``columns``
    that is present (matched without regard to case or surrounding spaces).

    Allows for what spreadsheets write: a byte order mark, line breaks inside
    cells, and rows that stop before their empty trailing cells, which read as
    ``""``. Raises ``CsvHeaderError`` when there is no header row or when one of
    ``columns`` appears twice. Other headers may repeat, since no value is read
    from them and unused columns are often exported with empty headers.
    """
    reader = csv.DictReader(
        StringIO(content.removeprefix("\ufeff"), newline=""), restval=""
    )
    if reader.fieldnames is None:
        raise CsvHeaderError("CSV file has no header row")

    headers = [(header.lower().strip(), header) for header in reader.fieldnames]
    counts = Counter(name for name, _header in headers)
    duplicates = [column for column in columns if counts[column] > 1]
    if duplicates:
        raise CsvHeaderError(
            f"Duplicate CSV column{'s' if len(duplicates) > 1 else ''}: "
            + ", ".join(duplicates)
        )
    return reader, {name: header for name, header in headers if name in columns}

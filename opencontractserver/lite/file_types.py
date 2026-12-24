"""The same file types on every computer."""

from __future__ import annotations

import mimetypes


def use_standard_file_types() -> None:
    """Have ``mimetypes`` prefer Python's own table to the system's.

    Django names the type of each file it serves with ``mimetypes``, which on
    Windows reads the registry, where any installed program may have changed it.
    A browser runs no script that is served as something else: with a wrong type
    for ``.mjs``, no PDF is ever shown.
    """
    standard = mimetypes.MimeTypes()
    for strict in (True, False):
        for extension, file_type in standard.types_map[strict].items():
            mimetypes.add_type(file_type, extension, strict)

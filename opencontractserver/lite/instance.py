"""One server per data directory.

The task queue, cache and channel layer live in the server's memory, and the
start-up recovery (``recovery.py``) assumes that whatever it finds unfinished in
the database belongs to a server that is gone. A second server on the same
directory would break both, so ``run_lite`` holds a lock on it.
"""

from __future__ import annotations

from pathlib import Path

from filelock import FileLock, Timeout

from opencontractserver.constants.lite import LITE_LOCK_FILENAME


class DataDirectoryInUse(Exception):
    """Another server is running on the data directory."""


def lock_data_directory(data_dir: Path) -> FileLock:
    """Lock ``data_dir`` until the returned lock is released or the process ends.

    The operating system drops the lock with the process, so a killed server
    leaves nothing to clean up.
    """
    lock = FileLock(data_dir / LITE_LOCK_FILENAME)
    try:
        lock.acquire(blocking=False)
    except Timeout as exc:
        raise DataDirectoryInUse(
            f"Another OpenContracts server is already running on {data_dir}."
        ) from exc
    return lock

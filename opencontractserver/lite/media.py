"""Uploaded files on local disk, reachable only through signed URLs.

Resolvers hand a file's URL to whoever may read the object it belongs to, and
the URL itself is the only thing the file request carries. On S3 and GCS it is
therefore presigned. Plain ``/media/<name>`` URLs would be guessable instead:
file names come from the uploaded document's name or its sequential id.
"""

from __future__ import annotations

import time
from urllib.parse import urlencode

from django.core.files.storage import FileSystemStorage
from django.core.signing import Signer
from django.utils.crypto import constant_time_compare

from opencontractserver.constants.lite import LITE_MEDIA_URL_LIFETIME_SECONDS

_SIGNER_SALT = "opencontractserver.lite.media"


def _signature(name: str, expires: str) -> str:
    return Signer(salt=_SIGNER_SALT).signature(f"{expires}:{name}")


def _expiry() -> str:
    """The end of the period after the current one, so the URL stays the same
    for a whole period and is never handed out about to expire."""
    period = LITE_MEDIA_URL_LIFETIME_SECONDS
    return str((int(time.time()) // period + 2) * period)


def is_valid_signature(name: str, expires: str, signature: str) -> bool:
    """Whether ``signature`` was made for this file and has not expired."""
    # The signature covers ``expires``, so a match also vouches for its format.
    return (
        constant_time_compare(signature, _signature(name, expires))
        and int(expires) > time.time()
    )


class SignedMediaStorage(FileSystemStorage):
    """``FileSystemStorage`` whose URLs carry an expiring signature."""

    def url(self, name):
        path = str(name).replace("\\", "/").lstrip("/")
        expires = _expiry()
        query = urlencode({"expires": expires, "signature": _signature(path, expires)})
        return f"{super().url(path)}?{query}"

"""Canonical site-relative frontend paths for backend-written links.

The frontend serves slug-shaped routes only (``frontend/src/App.tsx``):
``/d/:userIdent/:corpusIdent/:docIdent`` for a document in a corpus, with the
first segment being the CORPUS creator's slug (mirrors the frontend's
``buildCanonicalPath`` in ``navigationUtils.ts`` — corpus slugs are unique per
creator and the document slug resolves within that corpus). Any other shape
falls through to the ``*`` catch-all and renders the 404 page, so backend
writers must emit this canonical form.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qsl, urlencode

from opencontractserver.constants.links import (
    DOCUMENT_CREATOR_PARAM,
    DOCUMENT_VERSION_PARAM,
)


def with_query(path: str, **params: Any) -> str:
    """``path`` with those of ``params`` that are not ``None``. It may have some already."""
    query = urlencode(
        {key: value for key, value in params.items() if value is not None}
    )
    if not query:
        return path
    return f"{path}{'&' if '?' in path else '?'}{query}"


def query_values(query: str) -> dict[str, str]:
    """What a query says, read as the frontend does: the first value counts, also a blank one."""
    return dict(reversed(parse_qsl(query, keep_blank_values=True)))


def document_in_corpus_path(
    *,
    corpus_creator_slug: str | None,
    corpus_slug: str | None,
    document_slug: str | None,
    document_creator_slug: str | None,
    version_number: int | None = None,
) -> str | None:
    """Return ``/d/{corpus_creator}/{corpus}/{document}?by={document_creator}``.

    Document slugs are unique per creator only, and several people can add documents
    to a corpus. Without ``document_creator_slug`` the link opens the oldest one with
    the slug, so leave it out only if that is the one you mean.

    Returns ``None`` when any slug of the path is missing — callers should skip the
    link rather than write a path that 404s.
    """
    if not (corpus_creator_slug and corpus_slug and document_slug):
        return None
    return with_query(
        f"/d/{corpus_creator_slug}/{corpus_slug}/{document_slug}",
        **{
            DOCUMENT_CREATOR_PARAM: document_creator_slug or None,
            DOCUMENT_VERSION_PARAM: version_number,
        },
    )

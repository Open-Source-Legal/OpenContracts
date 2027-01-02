"""Canonical site-relative frontend paths for backend-written links.

The frontend serves slug-shaped routes only (``frontend/src/App.tsx``):
``/d/:userIdent/:corpusIdent/:docIdent`` for a document in a corpus, with the
first segment being the CORPUS creator's slug (corpus slugs are unique per
creator). Any other shape falls through to the ``*`` catch-all and renders the
404 page, so backend writers must emit this canonical form.

Document slugs are unique per creator too, and several people can add documents to
a corpus. So a link into a corpus also says whose document it means, with
``?creator=``. It always does, like ``getDocumentUrl`` in the frontend's
``navigationUtils.ts``: whether two documents share a slug depends on who looks, and a
link is for others as well. ``documents/services/addresses.py`` says what a link opens.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlencode

DOCUMENT_CREATOR_PARAM = "creator"


def document_in_corpus_path(
    *,
    corpus_creator_slug: str | None,
    corpus_slug: str | None,
    document_slug: str | None,
    document_creator_slug: str | None,
    version_number: int | None = None,
    annotation_id: int | None = None,
) -> str | None:
    """``/d/{corpus_creator_slug}/{corpus_slug}/{document_slug}?creator={...}``.

    Returns ``None`` when any slug is missing — callers should skip the link rather
    than write a path that 404s, or one that can open the document of somebody else.
    """
    slugs = (corpus_creator_slug, corpus_slug, document_slug, document_creator_slug)
    if not all(slugs):
        return None
    return _with_query(
        f"/d/{corpus_creator_slug}/{corpus_slug}/{document_slug}",
        {
            DOCUMENT_CREATOR_PARAM: document_creator_slug,
            "v": version_number,
            "ann": annotation_id,
        },
    )


def document_url(
    document: Any,
    corpus: Any = None,
    *,
    version_number: int | None = None,
    annotation_id: int | None = None,
) -> str | None:
    """Where ``document`` opens: in ``corpus``, or on its own without one.

    ``None`` if a slug is missing that the address needs.
    """
    creator_slug = document.creator.slug
    if corpus is not None:
        return document_in_corpus_path(
            corpus_creator_slug=corpus.creator.slug,
            corpus_slug=corpus.slug,
            document_slug=document.slug,
            document_creator_slug=creator_slug,
            version_number=version_number,
            annotation_id=annotation_id,
        )
    if not (creator_slug and document.slug):
        return None
    return _with_query(f"/d/{creator_slug}/{document.slug}", {"ann": annotation_id})


def document_creator_in(query: str) -> str | None:
    """The creator of the document that the query of a link into a corpus names."""
    return parse_qs(query).get(DOCUMENT_CREATOR_PARAM, [None])[0]


def _with_query(path: str, params: dict[str, Any]) -> str:
    query = urlencode(
        {key: value for key, value in params.items() if value is not None}
    )
    return f"{path}?{query}" if query else path

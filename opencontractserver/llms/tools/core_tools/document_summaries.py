"""Tools for reading, diffing, and updating document summary revisions."""

from typing import Any

from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization.corpuses import covered_documents

from ._helpers import _db_sync_to_async, reader, require_user


def _revisions(document_id: int, corpus_id: int, user_id: int | None):
    """The versions of a summary that this person can read, the first one first.

    ``ValueError`` for a corpus that they cannot read, or a document that they cannot
    open in it.
    """
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.services import DocumentSummaryService

    user = reader(user_id)
    if not BaseService.is_readable(Corpus, corpus_id, user):
        raise ValueError(f"Corpus with id={corpus_id} does not exist.")
    shown = covered_documents(user, corpus_id, own=True)
    if not shown.filter(pk=document_id).exists():
        raise ValueError(f"Document with id={document_id} does not exist.")
    return DocumentSummaryService.revisions(user, document_id, corpus_id)


def get_document_summary(
    document_id: int,
    corpus_id: int,
    truncate_length: int | None = None,
    from_start: bool = True,
    user_id: int | None = None,
) -> str:
    """Return the latest summary content for a document in a specific corpus.

    Parameters
    ----------
    document_id: int
        Primary key of the Document.
    corpus_id: int
        Primary key of the Corpus.
    truncate_length: int | None, optional
        If provided, returns at most this many characters.
    from_start: bool
        If True truncates from the beginning; otherwise from the end.
    user_id: int | None
        Whom the answer is for. ``None`` is an anonymous visitor.

    Returns
    -------
    str
        The latest summary that the user can read, or empty string if there is none.

    Raises
    ------
    ValueError
        If document or corpus doesn't exist.
    """
    latest = _revisions(document_id, corpus_id, user_id).last()
    content = (latest.snapshot or "") if latest else ""

    if truncate_length and truncate_length > 0:
        content = (
            content[:truncate_length] if from_start else content[-truncate_length:]
        )

    return content


def get_document_summary_versions(
    document_id: int,
    corpus_id: int,
    limit: int | None = None,
    user_id: int | None = None,
) -> list[dict[str, Any]]:
    """Get the version history for a document's summaries in a specific corpus.

    Parameters
    ----------
    document_id: int
        Primary key of the Document.
    corpus_id: int
        Primary key of the Corpus.
    limit: int | None, optional
        Maximum number of versions to return (most recent first).
    user_id: int | None
        Who reads it, filled in from the run. ``None`` is a visitor.

    Returns
    -------
    list[dict[str, Any]]
        List of revision data including version, author, created date, and checksums.

    Raises
    ------
    ValueError
        If document doesn't exist.
    """
    query = _revisions(document_id, corpus_id, user_id).order_by("-version")

    if limit and limit > 0:
        query = query[:limit]

    return [
        {
            "id": rev.id,
            "version": rev.version,
            "author_id": rev.author_id,
            "created": rev.created.isoformat() if rev.created else None,
            "checksum_base": rev.checksum_base,
            "checksum_full": rev.checksum_full,
            "has_snapshot": bool(rev.snapshot),
            "has_diff": bool(rev.diff),
        }
        for rev in query
    ]


def get_document_summary_diff(
    document_id: int,
    corpus_id: int,
    from_version: int,
    to_version: int,
    user_id: int | None = None,
) -> dict[str, Any]:
    """Get the diff between two summary versions.

    Parameters
    ----------
    document_id: int
        Primary key of the Document.
    corpus_id: int
        Primary key of the Corpus.
    from_version: int
        Starting version number.
    to_version: int
        Ending version number.
    user_id: int | None
        Who reads it, filled in from the run. ``None`` is a visitor.

    Returns
    -------
    dict[str, Any]
        Dictionary containing the diff and version information.

    Raises
    ------
    ValueError
        If document, versions don't exist or versions are invalid.
    """
    import difflib

    from opencontractserver.documents.models import DocumentSummaryRevision

    revisions = _revisions(document_id, corpus_id, user_id)
    try:
        from_rev = revisions.get(version=from_version)
        to_rev = revisions.get(version=to_version)
    except DocumentSummaryRevision.DoesNotExist as exc:
        raise ValueError(
            f"Revision version {from_version} or {to_version} not found for "
            f"document_id={document_id}, corpus_id={corpus_id}"
        ) from exc

    # Get content from snapshots
    from_content = from_rev.snapshot or ""
    to_content = to_rev.snapshot or ""

    # Generate diff
    diff_lines = list(
        difflib.unified_diff(
            from_content.splitlines(keepends=True),
            to_content.splitlines(keepends=True),
            fromfile=f"Version {from_version}",
            tofile=f"Version {to_version}",
            lineterm="",
        )
    )

    return {
        "from_version": from_version,
        "to_version": to_version,
        "from_author_id": from_rev.author_id,
        "to_author_id": to_rev.author_id,
        "from_created": from_rev.created.isoformat() if from_rev.created else None,
        "to_created": to_rev.created.isoformat() if to_rev.created else None,
        "diff": "\n".join(diff_lines),
        "from_content": from_content,
        "to_content": to_content,
    }


def update_document_summary(
    *,
    document_id: int,
    corpus_id: int,
    new_content: str,
    author_id: int | None = None,
    author=None,
) -> dict[str, Any]:
    """Create a new summary revision for a document in a specific corpus.

    Parameters
    ----------
    document_id: int
        Primary key of the Document.
    corpus_id: int
        Primary key of the Corpus.
    new_content: str
        The new summary content.
    author_id: int | None
        User ID of the author (if author object not provided).
    author: User | None
        User object of the author.

    Returns
    -------
    dict[str, Any]
        Information about the created revision including version number.

    Raises
    ------
    PermissionError
        If ``author_id`` names no user.
    ValueError
        If there is no author, or the author may not write this summary. The rule is
        ``authorization/corpuses.py::document_record_error``.
    """
    from opencontractserver.documents.services import DocumentSummaryService

    if author is None and author_id is None:
        raise ValueError("Provide either author or author_id.")
    if author is None:
        author = require_user(author_id, "update_document_summary")

    result = DocumentSummaryService.revise(author, document_id, corpus_id, new_content)
    if result.value is None:
        raise ValueError(f"Summary update failed: {result.error}")

    change, revision = result.value, result.value.revision
    if revision is None or not change.created:
        return {
            "created": False,
            "version": change.version,
            "message": "No change in content",
        }

    return {
        "created": True,
        "version": revision.version,
        "revision_id": revision.id,
        "author_id": revision.author_id,
        "created_at": revision.created.isoformat() if revision.created else None,
        "checksum": revision.checksum_full,
    }


def get_document_summary_at_version(
    document_id: int,
    corpus_id: int,
    version: int,
    user_id: int | None = None,
) -> str:
    """Get the summary content at a specific version.

    Parameters
    ----------
    document_id: int
        Primary key of the Document.
    corpus_id: int
        Primary key of the Corpus.
    version: int
        The version number to retrieve.
    user_id: int | None
        Who reads it, filled in from the run. ``None`` is a visitor.

    Returns
    -------
    str
        The summary content at the specified version.

    Raises
    ------
    ValueError
        If document or version doesn't exist.
    """
    from opencontractserver.documents.models import DocumentSummaryRevision

    revisions = _revisions(document_id, corpus_id, user_id)
    try:
        revision = revisions.get(version=version)
    except DocumentSummaryRevision.DoesNotExist as exc:
        raise ValueError(
            f"Version {version} not found for document_id={document_id}, corpus_id={corpus_id}"
        ) from exc

    return revision.snapshot or ""


# Async versions
async def aget_document_summary(
    document_id: int,
    corpus_id: int,
    truncate_length: int | None = None,
    from_start: bool = True,
    user_id: int | None = None,
) -> str:
    """Async version of get_document_summary."""
    return await _db_sync_to_async(get_document_summary)(
        document_id=document_id,
        corpus_id=corpus_id,
        truncate_length=truncate_length,
        from_start=from_start,
        user_id=user_id,
    )


async def aget_document_summary_versions(
    document_id: int,
    corpus_id: int,
    limit: int | None = None,
    user_id: int | None = None,
) -> list[dict[str, Any]]:
    """Async version of get_document_summary_versions."""
    return await _db_sync_to_async(get_document_summary_versions)(
        document_id=document_id,
        corpus_id=corpus_id,
        limit=limit,
        user_id=user_id,
    )


async def aget_document_summary_diff(
    document_id: int,
    corpus_id: int,
    from_version: int,
    to_version: int,
    user_id: int | None = None,
) -> dict[str, Any]:
    """Async version of get_document_summary_diff."""
    return await _db_sync_to_async(get_document_summary_diff)(
        document_id=document_id,
        corpus_id=corpus_id,
        from_version=from_version,
        to_version=to_version,
        user_id=user_id,
    )


async def aupdate_document_summary(
    *,
    document_id: int,
    corpus_id: int,
    new_content: str,
    author_id: int | None = None,
    author=None,
) -> dict[str, Any]:
    """Async version of update_document_summary."""
    return await _db_sync_to_async(update_document_summary)(
        document_id=document_id,
        corpus_id=corpus_id,
        new_content=new_content,
        author_id=author_id,
        author=author,
    )


async def aget_document_summary_at_version(
    document_id: int,
    corpus_id: int,
    version: int,
    user_id: int | None = None,
) -> str:
    """Async version of get_document_summary_at_version."""
    return await _db_sync_to_async(get_document_summary_at_version)(
        document_id=document_id,
        corpus_id=corpus_id,
        version=version,
        user_id=user_id,
    )

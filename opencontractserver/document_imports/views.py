"""
Multipart/form-data REST endpoints for document imports.

Replaces the base64-over-GraphQL upload paths from the frontend, which were
hitting Apollo's "Payload allocation size overflow" invariant for large
files (the entire base64 string had to be allocated as a JS string and
JSON-stringified into the GraphQL request body before any network I/O).

Endpoints
---------

POST /api/imports/documents/
    Single-document import. Body: multipart/form-data with ``file`` and
    metadata fields. See :class:`DocumentImportSerializer`.

POST /api/imports/documents-zip/
    Bulk zip import. Stages the archive via ``TemporaryFileHandle`` and
    queues ``process_documents_zip`` (see
    ``opencontractserver/tasks/import_tasks.py``). Returns a ``job_id``
    for status polling via the existing GraphQL job-status resolver.

POST /api/imports/zip-to-corpus/
    Bulk zip import **preserving folder structure** into a specific
    corpus. Queues ``import_zip_with_folder_structure``. Returns a
    ``job_id`` for status polling.

POST /api/imports/corpus/
    OpenContracts corpus-export zip import. Creates a new corpus owned
    by the requester and queues ``import_corpus`` to hydrate it from
    the export. Returns the placeholder ``corpus_id``.
"""

from __future__ import annotations

import logging
from typing import Any

from django.conf import settings
from django.core.files.uploadedfile import UploadedFile
from rest_framework import status
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import Serializer
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

from config.automation_auth import AutomationAuthentication
from config.rest_jwt_auth import GraphQLJWTAuthentication
from opencontractserver.document_imports.serializers import (
    ChunkedUploadPartSerializer,
    ChunkedUploadStartSerializer,
    CorpusExportImportSerializer,
    DocumentImportSerializer,
    DocumentsZipImportSerializer,
    ZipToCorpusImportSerializer,
)
from opencontractserver.document_imports.services import (
    ChunkedUploadError,
    CorpusImportResult,
    DocumentImportPermissionError,
    ImportResult,
    ZipImportResult,
    complete_chunked_upload,
    get_chunked_session_status,
    import_corpus_export_for_user,
    import_document_for_user,
    import_documents_zip_for_user,
    import_zip_to_corpus_for_user,
    normalise_optional,
    start_chunked_upload,
    store_chunk,
)
from opencontractserver.worker_uploads.auth import WorkerTokenAuthentication
from opencontractserver.worker_uploads.models import CorpusAccessToken

logger = logging.getLogger(__name__)


def _public_permission_message(code: str) -> str:
    """Map a service-layer permission-error code to a fixed, public-safe
    response string.

    The response body is built from these literals — never from
    ``str(exception)`` — so exception-derived data does not flow into the
    HTTP response (CodeQL: ``py/stack-trace-exposure``).
    """
    if code == DocumentImportPermissionError.USAGE_CAP:
        return (
            f"Your usage is capped at {settings.USAGE_CAPPED_USER_DOC_CAP_COUNT} "
            f"documents. Try deleting an existing document first or contact "
            f"the admin for a higher limit."
        )
    if code == DocumentImportPermissionError.BULK_UPLOAD_DENIED:
        return (
            "By default, usage-capped users cannot bulk upload documents. "
            "Please contact the admin to authorize your account."
        )
    if code == DocumentImportPermissionError.CORPUS_FORBIDDEN:
        # Anti-enumeration: the service collapses "corpus does not exist" and
        # "token not bound to this corpus" into the same CORPUS_FORBIDDEN code,
        # so this single response can't be diffed to probe which corpus ids exist.
        return "This worker token is not authorized for the specified corpus."
    return "You are not authorized to perform this import."


def _request_access_token(request) -> CorpusAccessToken | None:
    """Return the CorpusAccessToken iff the request used WorkerKey auth.

    ``WorkerTokenAuthentication`` sets ``request.auth`` to the token; JWT auth
    leaves it as the bearer string. Used to route worker-token imports through
    the token-aware service path.
    """
    return request.auth if isinstance(request.auth, CorpusAccessToken) else None


class DocumentImportThrottle(UserRateThrottle):
    """
    Per-endpoint throttle for document import requests.

    Default global ``user`` rate (1000/hour) is far too permissive for an
    upload endpoint where a single request can be hundreds of MB. The
    ``document_imports`` scope rate is read from
    ``REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']`` and is shared by both
    the single-document and bulk-zip views.
    """

    scope = "document_imports"


def _enforce_size_cap(uploaded: UploadedFile) -> None:
    """Refuse a file that is too large before anything reads it.

    ``DATA_UPLOAD_MAX_MEMORY_SIZE`` does not count the files of a multipart request.
    ``MAX_DOCUMENT_IMPORT_SIZE_BYTES`` is the cap for them, and 0 means none.
    """
    limit = settings.MAX_DOCUMENT_IMPORT_SIZE_BYTES
    if 0 < limit < (uploaded.size or 0):
        raise ChunkedUploadError(
            "File too large.", status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
        )


def _result_response(
    result: ImportResult | ZipImportResult | CorpusImportResult,
) -> Response:
    """The answer to an import, whether the file came in one request or in parts."""
    accepted = status.HTTP_202_ACCEPTED
    if not result.error:
        if isinstance(result, ImportResult) and result.document is not None:
            body = {"document_id": result.document.id, "status": result.status}
            return Response({"ok": True, **body}, status=status.HTTP_201_CREATED)
        if isinstance(result, ZipImportResult) and result.job_id is not None:
            message = f"Import started. Job ID: {result.job_id}"
            body = {"job_id": result.job_id, "message": message}
            return Response({"ok": True, **body}, status=accepted)
        if isinstance(result, CorpusImportResult) and result.corpus is not None:
            body = {"corpus_id": result.corpus.id, "message": "Import started."}
            return Response({"ok": True, **body}, status=accepted)
    return Response(
        {"ok": False, "error": result.error or "Import failed"},
        status=status.HTTP_400_BAD_REQUEST,
    )


class ImportView(APIView):
    """What the import endpoints have in common.

    The ways to sign in are listed, because the global ones include Session and Token.
    Nobody needs those here, and they would add CSRF to what can go wrong. The frontend
    sends a bearer JWT, and programs an automation credential or a ``WorkerKey``.
    """

    authentication_classes: list[Any] = [
        AutomationAuthentication,
        GraphQLJWTAuthentication,
        WorkerTokenAuthentication,
    ]
    permission_classes = [IsAuthenticated]
    throttle_classes: list[Any] = [DocumentImportThrottle]
    parser_classes: list[Any] = [MultiPartParser, FormParser]

    def validated(self, serializer_class: type[Serializer]) -> Any:
        serializer = serializer_class(data=self.request.data)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data

    def handle_exception(self, exc: Exception) -> Response:
        if isinstance(exc, DocumentImportPermissionError):
            logger.info("%s denied", type(self).__name__, extra={"code": exc.code})
            return Response(
                {"ok": False, "error": _public_permission_message(exc.code)},
                status=status.HTTP_403_FORBIDDEN,
            )
        if isinstance(exc, ChunkedUploadError):
            body: dict[str, Any] = {"ok": False, "error": exc.message}
            if exc.http_status == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE:
                body["max_bytes"] = settings.MAX_DOCUMENT_IMPORT_SIZE_BYTES
            return Response(body, status=exc.http_status)
        return super().handle_exception(exc)


class DocumentImportView(ImportView):
    """Single-document multipart import endpoint."""

    def post(self, request: Request) -> Response:
        data = self.validated(DocumentImportSerializer)
        uploaded: UploadedFile = data["file"]
        _enforce_size_cap(uploaded)

        # ``UploadedFile.name`` is typed Optional but the serializer guarantees a
        # file was provided, so we fall back to a sentinel only to satisfy the
        # type checker — the service relies on it for MIME-extension hints.
        filename: str = (
            normalise_optional(data.get("filename")) or uploaded.name or "upload"
        )
        file_bytes = uploaded.read()

        result = import_document_for_user(
            user=request.user,
            file_bytes=file_bytes,
            filename=filename,
            title=data["title"],
            description=normalise_optional(data.get("description")) or "",
            custom_meta=data.get("custom_meta") or {},
            make_public=bool(data.get("make_public", False)),
            add_to_corpus_id=normalise_optional(data.get("add_to_corpus_id")),
            add_to_folder_id=normalise_optional(data.get("add_to_folder_id")),
            add_to_folder_path=normalise_optional(data.get("add_to_folder_path")),
            slug=normalise_optional(data.get("slug")),
            access_token=_request_access_token(request),
        )
        return _result_response(result)


class DocumentsZipImportView(ImportView):
    """Bulk zip-archive multipart import endpoint."""

    authentication_classes = [AutomationAuthentication, GraphQLJWTAuthentication]

    def post(self, request: Request) -> Response:
        data = self.validated(DocumentsZipImportSerializer)
        uploaded: UploadedFile = data["file"]
        _enforce_size_cap(uploaded)

        result = import_documents_zip_for_user(
            user=request.user,
            zip_source=uploaded,
            zip_filename=uploaded.name,
            title_prefix=normalise_optional(data.get("title_prefix")),
            description=normalise_optional(data.get("description")),
            custom_meta=data.get("custom_meta") or None,
            make_public=bool(data.get("make_public", False)),
            add_to_corpus_id=normalise_optional(data.get("add_to_corpus_id")),
        )
        return _result_response(result)


class ZipToCorpusImportView(ImportView):
    """
    Bulk-zip import that **preserves folder structure** into a specific
    corpus. Replaces the legacy ``ImportZipToCorpus`` GraphQL mutation.
    """

    def post(self, request: Request) -> Response:
        data = self.validated(ZipToCorpusImportSerializer)
        uploaded: UploadedFile = data["file"]
        _enforce_size_cap(uploaded)

        result = import_zip_to_corpus_for_user(
            user=request.user,
            zip_source=uploaded,
            corpus_id=data["corpus_id"],
            target_folder_id=normalise_optional(data.get("target_folder_id")),
            title_prefix=normalise_optional(data.get("title_prefix")),
            description=normalise_optional(data.get("description")),
            custom_meta=data.get("custom_meta") or None,
            make_public=bool(data.get("make_public", False)),
            access_token=_request_access_token(request),
        )
        return _result_response(result)


class CorpusExportImportView(ImportView):
    """
    OpenContracts corpus-export zip import. Replaces the legacy
    ``UploadCorpusImportZip`` GraphQL mutation.

    Queues ``import_corpus`` to hydrate either an authorized existing corpus
    selected by ``corpus_id`` or, when omitted, a new placeholder corpus owned
    by the requester.
    """

    authentication_classes = [AutomationAuthentication, GraphQLJWTAuthentication]

    def post(self, request: Request) -> Response:
        data = self.validated(CorpusExportImportSerializer)
        uploaded: UploadedFile = data["file"]
        _enforce_size_cap(uploaded)

        result = import_corpus_export_for_user(
            user=request.user,
            zip_source=uploaded,
            corpus_id=normalise_optional(data.get("corpus_id")),
            reingest_and_remap=data["reingest_and_remap"],
        )
        return _result_response(result)


# ---------------------------------------------------------------------------
# Chunked (resumable) uploads
# ---------------------------------------------------------------------------
#
# Work around the 100 MB per-request body ceiling on upstream proxies
# (Cloudflare): the client POSTs ``start`` (declaring size + part count), PUTs
# each sub-ceiling part, then POSTs ``complete`` to reassemble + import. The
# heavy lifting lives in the service layer; these views are pure transport.


class ChunkedUploadPartThrottle(UserRateThrottle):
    """
    Looser throttle for individual part uploads.

    A single large file fans out into many part requests, so the strict
    ``document_imports`` scope (sized for whole-file imports) would
    throttle a legitimate multi-part upload. ``start`` and ``complete``
    stay on the strict scope; only the high-frequency part PUTs use this.
    """

    scope = "document_import_chunks"


class ChunkedUploadStartView(ImportView):
    """POST /api/imports/chunked/start/ — open a chunked-upload session."""

    parser_classes = [JSONParser]

    def post(self, request: Request) -> Response:
        data = self.validated(ChunkedUploadStartSerializer)
        session = start_chunked_upload(
            user=request.user,
            kind=data["kind"],
            filename=data["filename"],
            total_size=data["total_size"],
            chunk_size=data["chunk_size"],
            total_chunks=data["total_chunks"],
            metadata=data.get("metadata") or {},
            access_token=_request_access_token(request),
        )

        return Response(
            {
                "ok": True,
                "upload_id": str(session.id),
                "chunk_size": session.chunk_size,
                "total_chunks": session.total_chunks,
            },
            status=status.HTTP_201_CREATED,
        )


class ChunkedUploadPartView(ImportView):
    """
    PUT/POST /api/imports/chunked/<upload_id>/parts/<index>/ — upload one part.

    Both verbs are accepted: PUT is the natural idempotent semantic, but
    some proxies/clients are friendlier to POST for multipart bodies.
    """

    throttle_classes = [ChunkedUploadPartThrottle]

    def put(self, request: Request, upload_id: str, index: int) -> Response:
        info = store_chunk(
            user=request.user,
            upload_id=upload_id,
            index=index,
            chunk_file=self.validated(ChunkedUploadPartSerializer)["file"],
            access_token=_request_access_token(request),
        )

        return Response(
            {
                "ok": True,
                "index": index,
                "received_chunks": info.received_chunks,
                "total_chunks": info.total_chunks,
            },
            status=status.HTTP_200_OK,
        )

    def post(self, request: Request, upload_id: str, index: int) -> Response:
        return self.put(request, upload_id, index)


class ChunkedUploadCompleteView(ImportView):
    """POST /api/imports/chunked/<upload_id>/complete/ — reassemble + import."""

    # ``complete`` carries no request body — the upload id comes from the URL —
    # so a single JSON parser is sufficient. Declaring the multipart parsers
    # would make DRF attempt multipart parsing on an empty body for nothing.
    parser_classes = [JSONParser]

    def post(self, request: Request, upload_id: str) -> Response:
        _, result = complete_chunked_upload(
            user=request.user,
            upload_id=upload_id,
            access_token=_request_access_token(request),
        )
        return _result_response(result)


class ChunkedUploadStatusView(ImportView):
    """GET /api/imports/chunked/<upload_id>/ — progress (for resuming)."""

    throttle_classes = [ChunkedUploadPartThrottle]

    def get(self, request: Request, upload_id: str) -> Response:
        info = get_chunked_session_status(
            user=request.user,
            upload_id=upload_id,
            access_token=_request_access_token(request),
        )

        return Response(
            {
                "ok": True,
                "upload_id": info.session_id,
                "kind": info.kind,
                "status": info.status,
                "received_chunks": info.received_chunks,
                "total_chunks": info.total_chunks,
                "received_size": info.received_size,
                "total_size": info.total_size,
            },
            status=status.HTTP_200_OK,
        )

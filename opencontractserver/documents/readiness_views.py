"""Authenticated readiness observations and targeted repairs."""

from django.shortcuts import get_object_or_404
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from opencontractserver.constants.readiness import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services.corpus_documents import CorpusDocumentService
from opencontractserver.documents.models import Document
from opencontractserver.documents.readiness import (
    assess_document,
    assess_documents,
    request_repair,
)
from opencontractserver.shared.services.authorization import not_found, opened
from opencontractserver.shared.services.authorization.corpuses import covered_paths
from opencontractserver.shared.services.base import BaseService
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.worker_uploads.auth import WorkerView
from opencontractserver.worker_uploads.upload_recovery import receipts_for_token


def require_access(request, obj, permission):
    if BaseService.require_permission(obj, request.user, permission):
        raise NotFound()


def corpus_page(request, documents, corpus, *, viewer=None):
    try:
        after = int(request.query_params.get("after", 0))
        limit = int(request.query_params.get("limit", DEFAULT_PAGE_SIZE))
        if after < 0 or not 1 <= limit <= MAX_PAGE_SIZE:
            raise ValueError()
    except (ValueError, TypeError):
        raise ValidationError(
            f"after must be nonnegative; limit must be between 1 and {MAX_PAGE_SIZE}"
        )
    page = list(documents.filter(pk__gt=after).order_by("pk")[: limit + 1])
    return Response(
        {
            "schema_version": 1,
            "scope": "document_page",
            "corpus_id": corpus.pk,
            "documents": assess_documents(page[:limit], corpus, viewer=viewer),
            "next_after": page[limit - 1].pk if len(page) > limit else None,
        }
    )


class DocumentReadinessView(APIView):
    def _corpus(self, request, document, corpus_id):
        paths = covered_paths(request.user).filter(document=document)
        paths = paths.select_related("corpus")
        if corpus_id is not None:
            path = paths.filter(corpus_id=corpus_id).first()
            if path is None:
                not_found(request.user, Document, document.pk)
                not_found(request.user, Corpus, corpus_id)
                raise NotFound()
            return path.corpus
        # Prefer the newest path if the document has multiple aliases.
        path = paths.order_by("-created", "-pk").first()
        return path.corpus if path else None

    def _context(self, request, document_id):
        # Before the lookup, so the answer is the same if there is no document.
        corpus_id = request.query_params.get("corpus")
        if corpus_id is not None:
            try:
                corpus_id = int(corpus_id)
            except ValueError:
                raise ValidationError("corpus must be an integer id")
        document = Document.objects.filter(pk=document_id).first()
        if document is None:
            raise NotFound()  # In the words ``require_access`` uses for a hidden one.
        if request.method != "GET" or corpus_id is None:
            require_access(request, document, PermissionTypes.READ)
        corpus = self._corpus(request, document, corpus_id)
        if corpus:
            require_access(request, corpus, PermissionTypes.READ)
        opened(request.user, Document, document.pk)
        if corpus_id is not None:
            opened(request.user, Corpus, corpus.pk)
        return document, corpus

    def get(self, request, document_id):
        document, corpus = self._context(request, document_id)
        return Response(assess_document(document, corpus, viewer=request.user))

    def post(self, request, document_id):
        document, corpus = self._context(request, document_id)
        try:
            request_repair(document, corpus, user=request.user)
        except PermissionError:
            raise NotFound() from None
        # As they are by now. The repair may have waited for its lock.
        document, corpus = self._context(request, document_id)
        result = assess_document(document, corpus, viewer=request.user)
        return Response(result, status=202)


class CorpusReadinessView(APIView):
    def get(self, request, corpus_id):
        corpus = BaseService.get_or_none(Corpus, corpus_id, request.user)
        if corpus is None:
            raise NotFound()
        documents = CorpusDocumentService.get_corpus_documents(request.user, corpus)
        return corpus_page(request, documents, corpus, viewer=request.user)


class WorkerReadinessView(WorkerView):

    def _document(self, request, upload_id):
        upload = get_object_or_404(
            receipts_for_token(request.auth).select_related(
                "result_document", "corpus"
            ),
            pk=upload_id,
        )
        return upload

    def get(self, request, upload_id):
        upload = self._document(request, upload_id)
        if upload.result_document_id is None:
            return Response(
                {
                    "schema_version": 1,
                    "upload_id": str(upload.pk),
                    "state": "unavailable",
                    "generation": None,
                    "reasons": ["result_document_unavailable"],
                }
            )
        result = assess_document(upload.result_document, upload.corpus)
        result["upload_id"] = str(upload.pk)
        return Response(result)

    def post(self, request, upload_id):
        upload = self._document(request, upload_id)
        if upload.result_document_id is None:
            raise ValidationError("The upload has no result document to repair")
        result = request_repair(
            upload.result_document, upload.corpus, user=request.user, token=request.auth
        )
        result["upload_id"] = str(upload.pk)
        return Response(result, status=202)


class WorkerCorpusReadinessView(WorkerView):

    def get(self, request):
        # Match receipt status/lookup ownership across token rotation.
        documents = Document.objects.filter(
            pk__in=receipts_for_token(request.auth).values("result_document_id")
        )
        return corpus_page(request, documents, request.auth.corpus)

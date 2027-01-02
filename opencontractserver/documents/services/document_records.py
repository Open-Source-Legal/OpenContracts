"""What a corpus keeps about one of its documents: its metadata and its summary."""

from __future__ import annotations

from typing import Any

from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.shared.db_utils import MALFORMED_KEY
from opencontractserver.shared.services.authorization.corpuses import (
    active_paths,
    documents_in_corpus,
)
from opencontractserver.shared.services.authorization.ethical_walls import walled_rows
from opencontractserver.shared.services.authorization.other_rules import also_decides
from opencontractserver.shared.services.base import BaseService
from opencontractserver.types.enums import PermissionTypes


class DocumentRecordService(BaseService):
    """Who writes them. They are read with the corpus."""

    @classmethod
    def change_error(cls, user, corpus_id, document_id, action, records=None):
        """Why ``user`` may not write what a corpus keeps about a document, or ``""``.

        That is its metadata values and its summary. They belong to the corpus, so
        writing takes ``action`` there, and READ on the document itself. Owning the
        document or having written the last value gives no right of its own. A legal
        hold on the document covers them. ``records`` are the rows that would change, if
        there are any yet: a hold can name them instead.
        """
        if not user.is_authenticated:
            return "Authentication required"
        readable = cls.filter_visible(Document, user)
        try:
            contents = documents_in_corpus(readable, user, corpus_id)
            filed = Document.objects.filter(
                pk__in=active_paths(corpus_id).values("document_id")
            )
            found = contents.filter(pk=document_id).exists()
            if not found:
                cls.refused(user, Document, action, pk=document_id, among=filed)
                cls.went_without(user, Document, [document_id])
                cls.went_without(user, Corpus, [corpus_id])
        except MALFORMED_KEY:
            found = False
        if not found:
            return "Document not found or not accessible"
        kept = walled_rows(Document, user, action).filter(pk=document_id).first()
        if kept is None and records is not None:
            closed = walled_rows(records.model, user, action)
            kept = records.filter(pk__in=closed.values("pk")).first()
        if kept is not None:
            cls.refused(user, kept, action)
            return f"You don't have {action.value} permission on this document"
        corpus = Corpus.objects.get(pk=corpus_id)
        if cls.require_permission(corpus, user, action):
            return f"You don't have {action.value} permission on this corpus"
        return ""


def _keeps_records(user: Any, document: Document) -> bool:
    """In one of its corpuses."""
    paths = DocumentPath.objects.live(document=document)
    return any(
        not DocumentRecordService.change_error(
            user, path.corpus_id, document.pk, PermissionTypes.UPDATE
        )
        for path in paths
    )


also_decides(
    "documents.Document",
    "change its metadata and its summary in a corpus",
    "documents/services/document_records.py::change_error",
    _keeps_records,
)

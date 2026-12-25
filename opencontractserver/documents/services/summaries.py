"""Document summaries: the text a corpus keeps about one of its documents."""

from typing import Any, NamedTuple, Optional

from django.db import transaction

from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentSummaryRevision
from opencontractserver.shared.services import BaseService, ServiceResult
from opencontractserver.shared.services.authorization.corpuses import (
    document_record_error,
)
from opencontractserver.types.enums import PermissionTypes


class SummaryChange(NamedTuple):
    """``revision`` is the current one. Text that is the same as before adds none."""

    document: Document
    revision: Optional[DocumentSummaryRevision]
    created: bool

    @property
    def version(self) -> int:
        return self.revision.version if self.revision else 0


class DocumentSummaryService(BaseService):
    """The one way to write a summary for a user, from GraphQL and from an agent."""

    @classmethod
    def revise(
        cls,
        user,
        document_id: Any,
        corpus_id: Any,
        new_content: str,
        *,
        request: Optional[Any] = None,
    ) -> ServiceResult[SummaryChange]:
        """Add a version of the summary, written by ``user``."""
        error = document_record_error(
            user, corpus_id, document_id, PermissionTypes.UPDATE, request=request
        )
        if error:
            return ServiceResult.failure(error)

        with transaction.atomic():
            # One at a time: each version is numbered after the one before it.
            # Publishing locks the corpus first as well, then its documents.
            corpus = Corpus.objects.select_for_update().get(pk=corpus_id)
            document = Document.objects.get(pk=document_id)
            revision = document.update_summary(
                new_content=new_content, author=user, corpus=corpus
            )
        if revision is not None:
            return ServiceResult.success(SummaryChange(document, revision, True))
        latest = document.summary_revisions.filter(corpus=corpus).order_by("version")
        return ServiceResult.success(SummaryChange(document, latest.last(), False))

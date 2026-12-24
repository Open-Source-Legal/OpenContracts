"""Requester and corpus scope for queued export stages."""

import logging

from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services.corpus_documents import CorpusDocumentService
from opencontractserver.documents.models import Document
from opencontractserver.shared.services import BaseService
from opencontractserver.users.models import UserExport

logger = logging.getLogger(__name__)


class UserExportService(BaseService):
    @staticmethod
    def get_for_processing(export_id: int) -> UserExport:
        """Load the stored requester afresh; rejection never becomes anonymous."""
        export = UserExport.objects.select_related("creator").get(pk=export_id)
        if export.creator is None or not export.creator.is_active:
            raise PermissionError("Export requester is inactive or missing")
        return export

    @staticmethod
    def record_failure(export_id: int, error: Exception) -> None:
        """Mark the export as failed and withdraw any file it already has.

        The file is the input of the stage that failed, for example the PDFs
        that were still to be redacted. Never raises: the caller is about to
        re-raise ``error``. Loads the row directly, because an export whose
        requester was disabled has failed too.
        """
        try:
            export = UserExport.objects.get(pk=export_id)
            file_name, storage = export.file.name, export.file.storage
            export.file = ""
            export.errors = str(error) or type(error).__name__
            export.finished = None
            export.backend_lock = False
            export.save()
            if file_name:
                storage.delete(file_name)
        except Exception:
            logger.exception("Could not record the failure of export %s", export_id)

    @classmethod
    def get_corpus_context(
        cls, export_id: int, corpus_id: int
    ) -> tuple[UserExport, Corpus]:
        """Recheck StartCorpusExport's corpus READ gate at stage execution.

        This authorizes the corpus. Producers also check active membership
        and apply source visibility when selecting annotations and labels.
        """
        export = cls.get_for_processing(export_id)
        corpus = cls.get_or_none(Corpus, corpus_id, export.creator)
        if corpus is None:
            raise Corpus.DoesNotExist("Corpus matching query does not exist.")
        return export, corpus

    @classmethod
    def get_document_context(
        cls, export_id: int, corpus_id: int, document_id: int
    ) -> tuple[UserExport, Corpus, Document]:
        """Recheck the active path selected at enqueue, including CAML sources."""
        export, corpus = cls.get_corpus_context(export_id, corpus_id)
        document = CorpusDocumentService.get_corpus_documents(
            export.creator, corpus, include_caml=True
        ).get(pk=document_id)
        return export, corpus, document

"""Notes: where somebody may write one."""

from typing import Any

from opencontractserver.annotations.models import Note
from opencontractserver.documents.models import Document
from opencontractserver.shared.services import BaseService, ServiceResult
from opencontractserver.shared.services.authorization.annotations import (
    creation_parents,
)
from opencontractserver.types.enums import PermissionTypes


class NoteService(BaseService):
    """Writing notes, for GraphQL and for agents."""

    DOCUMENT_NOT_FOUND = "Document not found."
    CORPUS_NOT_FOUND = "Corpus not found."
    PARENT_NOT_FOUND = "Parent note not found."

    @classmethod
    def create_note(
        cls,
        user: Any,
        *,
        document_id: Any,
        title: str,
        content: str,
        corpus_id: Any = None,
        parent_id: Any = None,
    ) -> "ServiceResult[Note]":
        """Write a note on a document as ``user``, below the note ``parent_id`` if given.

        In a corpus that takes what any annotation takes there (``creation_parents``).
        Without one it takes CREATE on the document. The parent is a note that they can
        read, on the same document and in the same corpus.
        """
        if corpus_id is not None:
            parents = creation_parents(user, corpus_id, document_id)
            if parents is None:
                return ServiceResult.failure(cls.CORPUS_NOT_FOUND)
            document, corpus = parents
        else:
            corpus = None
            document = cls.get_or_none(
                Document, document_id, user, PermissionTypes.CREATE
            )
            if document is None:
                return ServiceResult.failure(cls.DOCUMENT_NOT_FOUND)

        parent = None
        if parent_id is not None:
            parent = cls.get_or_none(Note, parent_id, user)
            if (
                parent is None
                or parent.document_id != document.pk
                or parent.corpus_id != (corpus.pk if corpus else None)
            ):
                return ServiceResult.failure(cls.PARENT_NOT_FOUND)

        note = Note.objects.create(
            document=document,
            corpus=corpus,
            parent=parent,
            title=title,
            content=content,
            creator=user,
        )
        return ServiceResult.success(note)

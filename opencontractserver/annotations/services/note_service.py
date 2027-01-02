"""Notes: where somebody may write one, and who changes it."""

from typing import Any, NamedTuple

from opencontractserver.annotations.models import Note
from opencontractserver.documents.models import Document
from opencontractserver.shared.services import BaseService, ServiceResult
from opencontractserver.shared.services.authorization.annotations import (
    creation_parents,
)
from opencontractserver.shared.services.authorization.other_rules import also_decides
from opencontractserver.shared.services.authorization.roles import owns
from opencontractserver.types.enums import PermissionTypes


class NoteEdit(NamedTuple):
    """A note, its version, and whether that is a new one."""

    note: Note
    version: int
    is_new: bool


class NoteService(BaseService):
    """Writing notes, for GraphQL and for agents."""

    NOT_FOUND = "Note not found or you do not have permission to update it."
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

    @classmethod
    def update_note(
        cls, user: Any, note_pk: Any, *, content: str, title: str | None = None
    ) -> ServiceResult[NoteEdit]:
        """Write ``content`` as the next version of a note. Only its author may.

        With the same content as before, nothing is saved.
        """
        note = cls.get_or_none(Note, note_pk, user, PermissionTypes.UPDATE)
        if note is None or not owns(user, note, PermissionTypes.UPDATE):
            return ServiceResult.failure(cls.NOT_FOUND)
        if title is not None:
            note.title = title
        revision = note.version_up(new_content=content, author=user)
        if revision is None:
            return ServiceResult.success(NoteEdit(note, note.revisions.count(), False))
        note.refresh_from_db()
        return ServiceResult.success(NoteEdit(note, revision.version, True))


also_decides(
    "annotations.Note",
    "change its text",
    "annotations/services/note_service.py::update_note",
    lambda user, note: NoteService.user_has(note, user, PermissionTypes.UPDATE)
    and owns(user, note, PermissionTypes.UPDATE),
)

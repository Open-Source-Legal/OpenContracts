"""Extract result queries requiring source, parent and document access."""

from typing import Optional

from django.db import transaction
from django.db.models import Exists, OuterRef, QuerySet

from opencontractserver.corpuses.models import Corpus
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.shared.db_utils import hold_row, lock_current
from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization import (
    one_of,
    refused,
)
from opencontractserver.shared.services.authorization.deletion import (
    column_reaches_beyond,
)
from opencontractserver.shared.services.authorization.roles import own_row
from opencontractserver.shared.services.authorization.sources import (
    editable_columns,
    editable_fieldsets,
    extract_details,
)
from opencontractserver.shared.services.conventions import ServiceResult
from opencontractserver.types.enums import PermissionTypes


class ExtractService(BaseService):
    """
    Optimized queries for Extract model with hybrid permission model.

    Permission model:
    - Extract has its own permissions (can be shared independently)
    - BUT visibility requires corpus permissions too
    - Datacells within are filtered by document permissions
    """

    @staticmethod
    def editable_fieldset(user, fieldset_id) -> "Fieldset | None":
        """An extraction schema that the user may change."""
        return one_of(
            editable_fieldsets(user),
            fieldset_id,
            user,
            PermissionTypes.UPDATE,
            among=Fieldset.objects.filter(corpus__isnull=True),
        )

    @staticmethod
    def editable_column(user, column_id) -> "Column":
        """A column of such a schema. Raises ``Column.DoesNotExist``."""
        return one_of(
            editable_columns(user),
            column_id,
            user,
            PermissionTypes.UPDATE,
            among=ExtractService._schema_columns(),
            required=True,
        )

    @staticmethod
    def _schema_columns() -> QuerySet:
        """The others belong to a metadata schema, which is changed in its corpus."""
        return Column.objects.filter(fieldset__corpus__isnull=True)

    @staticmethod
    def _editable(user) -> QuerySet:
        """Extracts the user can read and UPDATE."""
        return BaseService.allowed(Extract.objects.all(), user, PermissionTypes.UPDATE)

    @classmethod
    def editable_datacell(cls, user, datacell_id) -> "Datacell":
        """A cell the user may approve, reject or correct.

        That takes UPDATE on the extract, as its creator or through a grant, and
        READ on the document. Raises ``Datacell.DoesNotExist``.
        """
        # Metadata values belong to no extract. They are set through their corpus.
        cells = Datacell.objects.filter(extract__isnull=False)
        update = PermissionTypes.UPDATE
        return one_of(
            cls.allowed(cells, user, update),
            datacell_id,
            user,
            update,
            among=cells,
            required=True,
        )

    @classmethod
    def lock_editable(cls, user, extract_id, *, among=None) -> "Extract | None":
        """An extract that ``user`` may change, locked until the transaction ends.

        Its corpus and its documents go together, and its corpus decides which fieldsets
        go with it. All of them stay the same until then. ``among`` is for ``refused``.
        """
        update = PermissionTypes.UPDATE
        found = one_of(cls._editable(user), extract_id, user, update, among=among)
        if found is None:
            return None
        try:
            extract = cls._lock_with_corpus(found)
        except Extract.DoesNotExist:
            return None
        # It may have moved to another corpus before it was locked.
        return None if cls.require_permission(extract, user, update) else extract

    @staticmethod
    def _lock_with_corpus(extract: Extract) -> Extract:
        """``extract`` as it is now. It leaves its corpus only once that is unlocked.

        The corpus comes first: whoever publishes or deletes one locks it, and then its
        documents and its extracts.
        """
        place = Extract.objects.filter(pk=extract.pk).values_list(
            "corpus_id", flat=True
        )
        corpus_id = extract.corpus_id
        while True:
            with transaction.atomic():
                hold_row(Corpus.objects.filter(pk=corpus_id))
                moved_to = place.first()
                if moved_to == corpus_id:
                    return lock_current(extract)
                # Let go of the corpus that it has left. Whoever holds the other one
                # can be waiting for this.
                transaction.set_rollback(True)
            corpus_id = moved_to

    @classmethod
    def editable_for_documents(cls, user, extract_id) -> "Extract":
        """Changing membership requires a readable, open extract and UPDATE.

        The extract stays in its corpus until the transaction ends.
        """
        extract = cls.lock_editable(
            user, extract_id, among=Extract.objects.filter(finished__isnull=True)
        )
        if extract is None:
            raise PermissionError("Extract not found or access denied.")
        if extract.finished is not None:
            raise ValueError("A finished extract cannot be edited.")
        return extract

    @classmethod
    def for_action(
        cls, action, corpus, fieldset, creator_id: int
    ) -> tuple["Extract", bool]:
        """The extract that collects the cells of ``action`` in ``corpus``, and whether
        it is new. It stays in the corpus until the transaction ends.

        Its name and its creator can change, so they are not what it is found by.
        """
        # As in ``_lock_with_corpus``. None of its extracts can leave it from here on.
        hold_row(Corpus.objects.filter(pk=corpus.pk))
        return Extract.objects.get_or_create(
            corpus=corpus,
            fieldset=fieldset,
            corpus_action=action,
            defaults={
                "name": f"Action {action.name} for {corpus.title}",
                "creator_id": creator_id,
            },
        )

    @classmethod
    def startable(cls, user, extract_id) -> "Extract | None":
        """The extract, if ``user`` may run it: with UPDATE, and READ on its schema.

        ``run_extract`` asks again.
        """
        schemas = cls.filter_visible(Fieldset, user)
        return one_of(
            cls._editable(user).filter(fieldset__in=schemas),
            extract_id,
            user,
            PermissionTypes.UPDATE,
        )

    @classmethod
    def delete_column(cls, user, column_pk) -> ServiceResult[None]:
        """Delete a column of an extraction schema. For its author only.

        Its values go with it, in every extract that uses the schema. So nobody may
        delete a column with values that they could not delete otherwise.
        """
        delete = PermissionTypes.DELETE
        with transaction.atomic():
            # The lock keeps an extract from adding a value after the check.
            columns = Column.objects.select_for_update(of=("self",))
            columns = columns.filter(fieldset__in=editable_fieldsets(user))
            column = own_row(
                columns, column_pk, user, delete, among=cls._schema_columns()
            )
            if column is None:
                return ServiceResult.failure("Column not found or access denied.")
            if column_reaches_beyond(user, column):
                refused(user, column, delete)
                return ServiceResult.failure(
                    "This column has values in an extract that you cannot delete."
                )
            if kept := cls.require_deletable(column, user):
                return ServiceResult.failure(kept)
            cls.log_action("Deleted", column, user)
            column.delete()
        return ServiceResult.success(None)

    @classmethod
    def check_extract_permission(
        cls, user, extract_id: int
    ) -> tuple[bool, Optional["Extract"]]:
        """
        Check if user can access an extract.
        Returns (has_permission, extract_object)

        Args:
            user: The requesting user
            extract_id: The extract ID to check
        """
        row = cls.get_or_none(Extract, extract_id, user)
        return row is not None, row

    @classmethod
    def get_visible_extracts(
        cls,
        user,
        corpus_id: Optional[int] = None,
    ) -> QuerySet:
        """
        Get extracts visible to user based on:
        1. User has permission on extract object
        2. User has READ permission on corpus

        Args:
            user: The requesting user
            corpus_id: Optional corpus ID to scope the query
        """
        qs = extract_details(user, corpus_id)
        qs = (
            qs.annotate(
                _fieldset_visible=Exists(
                    cls.filter_visible(Fieldset, user).filter(
                        pk=OuterRef("fieldset_id")
                    )
                )
            )
            .select_related("fieldset", "corpus", "creator", "corpus_action")
            .prefetch_related("fieldset__columns")
        )

        return qs

    @classmethod
    def get_extract_datacells(
        cls, extract: "Extract", user, document_id: Optional[int] = None
    ) -> QuerySet:
        """
        Get datacells from an extract, filtered by document permissions.
        """
        qs = cls.filter_visible(Datacell, user).filter(extract=extract)
        if document_id is not None:
            qs = qs.filter(document_id=document_id)
        else:
            qs = qs.filter(document__in=extract.documents.values("pk"))

        return (
            qs.annotate(
                _column_visible=Exists(
                    cls.filter_visible(Column, user).filter(pk=OuterRef("column_id"))
                )
            )
            .select_related(
                "extract",
                "column",
                "column__fieldset",
                "document",
                "approved_by",
                "rejected_by",
            )
            .order_by("pk")
        )

    @classmethod
    def get_visible_documents(cls, extract: "Extract", user) -> QuerySet:
        """Return the extract's documents the ``user`` can READ.

        Effective permission is ``MIN(document, corpus)`` per CLAUDE.md, so a
        single bulk ``visible_to_user`` filter replaces a per-document
        permission loop (no N+1). Mirrors the document-filtering used by
        :meth:`get_extract_datacells`.

        scoped admin access (2026-05): superusers are computed like a normal
        user — ``visible_to_user`` carries no all-documents bypass.
        """
        from opencontractserver.documents.models import Document

        return (
            cls.filter_visible(Document, user)
            .filter(id__in=extract.documents.values("id"))
            .order_by("pk")
        )

    @classmethod
    def filter_documents_in_scope(cls, user, corpus, documents: QuerySet) -> QuerySet:
        """Narrow ``documents`` to those a cell run over ``corpus`` accepts.

        Use it wherever documents are added to an extract, so no row is stored
        that ``cell_document.authorized_corpus`` will refuse at run time. Bulk
        adds of a whole corpus may call
        ``CorpusDocumentService.get_corpus_documents_visible_to_user`` directly:
        it is the same rule. Extraction returns and persists document text, so
        a corpus extract uses the ``MIN(document, corpus)`` semantic
        (:meth:`CorpusDocumentService.get_corpus_documents_visible_to_user`),
        like authority enrichment. That service requires a *live* path, a
        subset of the surviving paths the worker accepts, so every row admitted
        here passes the worker unless access or membership changes later. A
        corpus-less extract runs any document the user can read.
        """
        from opencontractserver.corpuses.services import CorpusDocumentService
        from opencontractserver.documents.models import Document

        if corpus is None:
            allowed = cls.filter_visible(Document, user)
        else:
            allowed = CorpusDocumentService.get_corpus_documents_visible_to_user(
                user, corpus, include_caml=True
            )
        return documents.filter(pk__in=allowed.values("pk"))

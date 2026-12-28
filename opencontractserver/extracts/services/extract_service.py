"""Extract result queries requiring source, parent and document access."""

from typing import TYPE_CHECKING, Any, Optional

from django.db import transaction
from django.db.models import Exists, OuterRef, QuerySet

from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization import log_denial, one_of
from opencontractserver.shared.services.authorization.deletion import (
    column_reaches_beyond,
)
from opencontractserver.shared.services.authorization.roles import own_row
from opencontractserver.shared.services.authorization.sources import (
    editable_fieldsets,
    extract_details,
)
from opencontractserver.shared.services.conventions import ServiceResult
from opencontractserver.types.enums import PermissionTypes

if TYPE_CHECKING:
    from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset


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
        from opencontractserver.extracts.models import Fieldset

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
        from opencontractserver.extracts.models import Column

        return one_of(
            Column.objects.filter(fieldset__in=editable_fieldsets(user)),
            column_id,
            user,
            PermissionTypes.UPDATE,
            among=ExtractService._schema_columns(),
            required=True,
        )

    @staticmethod
    def _schema_columns() -> QuerySet:
        """The others belong to a metadata schema, which is changed in its corpus."""
        from opencontractserver.extracts.models import Column

        return Column.objects.filter(fieldset__corpus__isnull=True)

    @staticmethod
    def _editable(user) -> QuerySet:
        """Extracts the user can read and UPDATE."""
        from opencontractserver.extracts.models import Extract

        return BaseService.allowed(Extract.objects.all(), user, PermissionTypes.UPDATE)

    @classmethod
    def editable_datacell(cls, user, datacell_id) -> "Datacell":
        """A cell the user may approve, reject or correct.

        That takes UPDATE on the extract, as its creator or through a grant, and
        READ on the document. Raises ``Datacell.DoesNotExist``.
        """
        from opencontractserver.documents.models import Document
        from opencontractserver.extracts.models import Datacell

        rows = Datacell.objects.filter(
            extract__in=cls._editable(user),
            document__in=cls.filter_visible(Document, user),
        )
        return one_of(
            rows,
            datacell_id,
            user,
            PermissionTypes.UPDATE,
            # Metadata values belong to no extract. They are set through their corpus.
            among=Datacell.objects.filter(extract__isnull=False),
            required=True,
        )

    @classmethod
    def editable_for_documents(cls, user, extract_id) -> "Extract":
        """Changing membership requires a readable, open extract and UPDATE."""
        from opencontractserver.extracts.models import Extract

        extract = one_of(
            cls._editable(user).select_related("corpus"),
            extract_id,
            user,
            PermissionTypes.UPDATE,
            among=Extract.objects.filter(finished__isnull=True),
        )
        if extract is None:
            raise PermissionError("Extract not found or access denied.")
        if extract.finished is not None:
            raise ValueError("A finished extract cannot be edited.")
        return extract

    @classmethod
    def delete_column(cls, user, column_pk) -> ServiceResult[None]:
        """Delete a column of an extraction schema. For its author only.

        Its values go with it, in every extract that uses the schema. So nobody may
        delete a column with values that they could not delete otherwise.
        """
        from opencontractserver.extracts.models import Column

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
                log_denial(user, column, delete)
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
        cls, user, extract_id: int, context: Optional[Any] = None
    ) -> tuple[bool, Optional["Extract"]]:
        """
        Check if user can access an extract.
        Returns (has_permission, extract_object)

        Args:
            user: The requesting user
            extract_id: The extract ID to check
            context: Optional GraphQL context (``info.context``) threaded into
                ``user_can`` so Tier-2 request-scoped permission caching applies.
        """
        try:
            row = extract_details(user).filter(pk=extract_id).first()
        except (TypeError, ValueError, OverflowError):
            return False, None
        return row is not None, row

    @classmethod
    def get_visible_extracts(
        cls,
        user,
        corpus_id: Optional[int] = None,
        context: Optional[Any] = None,
    ) -> QuerySet:
        """
        Get extracts visible to user based on:
        1. User has permission on extract object
        2. User has READ permission on corpus

        Args:
            user: The requesting user
            corpus_id: Optional corpus ID to scope the query
            context: Optional GraphQL context (``info.context``) threaded into
                ``user_can`` so Tier-2 request-scoped permission caching applies.
        """
        from opencontractserver.extracts.models import Fieldset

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
        from opencontractserver.documents.models import Document
        from opencontractserver.extracts.models import Column, Datacell

        documents = cls.filter_visible(Document, user)
        if document_id is not None:
            documents = documents.filter(pk=document_id)
        else:
            documents = documents.filter(pk__in=extract.documents.values("pk"))
        qs = Datacell.objects.filter(
            extract__in=extract_details(user).filter(pk=extract.pk),
            document__in=documents,
        )

        # Optimize query
        qs = (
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
            .prefetch_related("sources")
            .distinct()
        )

        return qs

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
    def filter_documents_in_scope(
        cls, user, corpus, documents: QuerySet, *, request: Any = None
    ) -> QuerySet:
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
                user, corpus, include_caml=True, request=request
            )
        return documents.filter(pk__in=allowed.values("pk"))

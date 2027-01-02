"""Document metadata queries using the shared in-corpus READ rule."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from django.db.models import QuerySet
from django.utils import timezone

from opencontractserver.extracts.models import Column, Datacell, Fieldset
from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization import went_without
from opencontractserver.shared.services.authorization.annotation_rights import (
    view_rights,
)
from opencontractserver.shared.services.authorization.corpuses import (
    covered_documents,
    document_record_error,
)
from opencontractserver.shared.services.authorization.ethical_walls import (
    fence,
    walled_rows,
)
from opencontractserver.shared.services.authorization.other_rules import also_decides
from opencontractserver.shared.services.authorization.sources import unwalled_cells
from opencontractserver.shared.services.conventions import ServiceResult
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

# One answer for a field that is missing, elsewhere or hidden.
NO_SUCH_FIELD = "Column not found, or it does not belong to corpus metadata schema"


class MetadataService(BaseService):
    """
    Optimized metadata (Datacell) queries with permission filtering.

    Permission model (same as annotations):
    - Active membership can supply READ within a readable corpus.
    - Inherited READ never supplies an independent write grant.

    Use this optimizer for:
    - Fetching metadata for single documents
    - Batch fetching metadata for multiple documents (N+1 fix)
    - Any query that needs permission-aware metadata access

    The fields of a metadata schema, and the values in them, change with the corpus,
    whoever made them (``sources.py::COLUMN_CHANGES``).
    """

    @staticmethod
    def values(**lookups) -> QuerySet[Datacell]:
        """The cells that hold metadata.

        An extract can run on the metadata schema too. Its cells have the same
        columns, but belong to the extract and are read and changed with it.
        """
        return Datacell.objects.filter(extract__isnull=True, **lookups)

    @classmethod
    def _shown(cls, user, schema, manual_only=True, **lookups) -> QuerySet[Datacell]:
        """The values in ``schema`` that no wall closes to ``user``.

        The caller has asked whether they can open the documents.
        """
        rows = cls.values(column__fieldset=schema, **lookups)
        if manual_only:
            rows = rows.filter(column__is_manual_entry=True)
        return rows.filter(unwalled_cells(user))

    @staticmethod
    def is_used_by_extract(column) -> bool:
        """Whether an extract has cells for this field, which would go with it."""
        return Datacell.objects.filter(column=column, extract__isnull=False).exists()

    @staticmethod
    def set_value(user, document, column, value) -> tuple[Datacell, bool]:
        """Write one metadata value. Returns its cell and whether that is new.

        Checks no rights: see ``check_metadata_mutation_permission``.
        """
        return Datacell.objects.update_or_create(
            document=document,
            column=column,
            extract=None,
            defaults={
                "data": {"value": value},
                "data_definition": column.output_type,
                "creator": user,
                "completed": timezone.now(),
            },
        )

    @classmethod
    def set_document_value(
        cls, user, document_pk: int, corpus_pk: int, column_pk: int, value: Any
    ) -> ServiceResult[Datacell]:
        """Write one value of a document. That takes UPDATE on the corpus, and READ on the
        document in it."""
        from opencontractserver.documents.models import Document

        column, error = cls._field_to_fill(
            user, document_pk, corpus_pk, column_pk, PermissionTypes.UPDATE
        )
        if column is None:
            return ServiceResult.failure(error)
        document = Document.objects.filter(pk=document_pk).first()
        if document is None:
            return ServiceResult.failure("Document not found")
        datacell, is_new = cls.set_value(user, document, column, value)
        if is_new:
            set_permissions_for_obj_to_user(
                user, datacell, [PermissionTypes.CRUD], is_new=True
            )
        return ServiceResult.success(datacell)

    @classmethod
    def delete_document_value(
        cls, user, document_pk: int, corpus_pk: int, column_pk: int
    ) -> ServiceResult[None]:
        """Delete one value of a document. That takes DELETE on the corpus, and READ on the
        document in it."""
        column, error = cls._field_to_fill(
            user, document_pk, corpus_pk, column_pk, PermissionTypes.DELETE
        )
        if column is None:
            return ServiceResult.failure(error)
        datacell = cls.values(document_id=document_pk, column=column).first()
        if datacell is None:
            return ServiceResult.failure("Metadata value not found")
        datacell.delete()
        return ServiceResult.success(None)

    @classmethod
    def _field_to_fill(
        cls,
        user,
        document_pk: int,
        corpus_pk: int,
        column_pk: int,
        action: PermissionTypes,
    ) -> ServiceResult[Column]:
        """The field, if ``user`` may do ``action`` to what this document has in it."""
        may_change, error = cls.check_metadata_mutation_permission(
            user, document_pk, corpus_pk, action.value, column_pk
        )
        if not may_change:
            return ServiceResult.failure(error)
        _, error, column = cls.validate_metadata_column(column_pk, corpus_pk)
        if column is None:
            return ServiceResult.failure(error)
        return ServiceResult.success(column)

    CHOICES_MISSING = "Choice fields require 'choices' in validation_config"

    @classmethod
    def create_column(
        cls,
        user,
        corpus_pk: Any,
        *,
        name: str,
        data_type: str,
        validation_config: dict | None = None,
        default_value: Any = None,
        help_text: str | None = None,
        display_order: int = 0,
    ) -> ServiceResult[Column]:
        """A new field in the metadata schema of a corpus. That takes UPDATE on it."""
        from opencontractserver.corpuses.models import Corpus

        corpus = cls.get_or_none(Corpus, corpus_pk, user, PermissionTypes.UPDATE)
        if corpus is None:
            return ServiceResult.failure(
                "Corpus not found or you do not have permission to update it."
            )
        schema = cls._schema_of(corpus, user)
        if data_type not in cls.METADATA_DATA_TYPES:
            return ServiceResult.failure(
                "Invalid data type. Must be one of: "
                f"{', '.join(cls.METADATA_DATA_TYPES)}"
            )
        if data_type in cls._CHOICE_TYPES and "choices" not in (
            validation_config or {}
        ):
            return ServiceResult.failure(cls.CHOICES_MISSING)
        column = cls._add_column(
            user,
            schema,
            name=name,
            data_type=data_type,
            validation_config=validation_config,
            default_value=default_value,
            help_text=help_text or "",
            display_order=display_order,
        )
        return ServiceResult.success(column)

    @classmethod
    def update_column(
        cls, user, column_pk: Any, **changes: Any
    ) -> ServiceResult[Column]:
        """Change these fields of a metadata field, also to ``None``."""
        column = cls._field_to_change(user, column_pk, PermissionTypes.UPDATE)
        if column is None:
            return ServiceResult.failure(
                "Column not found or you do not have permission to update it."
            )
        if not column.is_manual_entry:
            return ServiceResult.failure("Only manual entry columns can be updated")
        if (
            "validation_config" in changes
            and column.data_type in cls._CHOICE_TYPES
            and "choices" not in changes["validation_config"]
        ):
            return ServiceResult.failure(cls.CHOICES_MISSING)
        for field, value in changes.items():
            setattr(column, field, value)
        column.save()
        return ServiceResult.success(column)

    @classmethod
    def delete_column(cls, user, column_pk: Any) -> ServiceResult[None]:
        """Delete a metadata field, with its values.

        Whoever may edit the corpus has no say over the results of an extract. A field
        that one uses stays.
        """
        column = cls._field_to_change(user, column_pk, PermissionTypes.DELETE)
        if column is None:
            return ServiceResult.failure(
                "Column not found or you do not have permission to delete it."
            )
        # The columns of an extraction schema go with ``ExtractService.delete_column``.
        if not column.is_manual_entry:
            return ServiceResult.failure("Only manual entry columns can be deleted")
        if cls.is_used_by_extract(column):
            return ServiceResult.failure(
                "An extract uses this field, so it cannot be deleted."
            )
        if kept := cls.require_deletable(column, user):
            return ServiceResult.failure(kept)
        column.delete()
        return ServiceResult.success(None)

    @classmethod
    def _field_to_change(
        cls, user, column_pk: Any, action: PermissionTypes
    ) -> Column | None:
        """A field of the metadata schema of a corpus. ``None`` for any other column too, so
        there is one answer for all of them."""
        fields = cls.filter_visible(Column, user).filter(fieldset__corpus__isnull=False)
        column = cls.find(fields.select_related("fieldset__corpus"), column_pk, user)
        if column is None or cls.require_permission(column, user, action):
            return None
        return column

    @staticmethod
    def _schema_of(corpus, user) -> Fieldset:
        """The metadata schema of ``corpus``. ``user`` gets a new one if it has none."""
        schema = getattr(corpus, "metadata_schema", None)
        if schema is None:
            schema = Fieldset.objects.create(
                name=f"{corpus.title} Metadata",
                description=f"Metadata schema for {corpus.title}",
                corpus=corpus,
                creator=user,
            )
            set_permissions_for_obj_to_user(
                user, schema, [PermissionTypes.CRUD], is_new=True
            )
        return schema

    @staticmethod
    def _add_column(
        user,
        schema: Fieldset,
        *,
        data_type: str,
        validation_config: dict | None,
        **fields: Any,
    ) -> Column:
        column = Column.objects.create(
            fieldset=schema,
            data_type=data_type,
            validation_config=validation_config or {},
            is_manual_entry=True,
            output_type=data_type.lower(),  # For compatibility
            creator=user,
            **fields,
        )
        set_permissions_for_obj_to_user(
            user, column, [PermissionTypes.CRUD], is_new=True
        )
        return column

    @classmethod
    def _compute_effective_permissions(
        cls, user, document_id: int, corpus_id: int
    ) -> tuple[bool, bool, bool, bool]:
        return view_rights(user, document_id, corpus_id)[:4]

    @classmethod
    def get_corpus_metadata_columns(
        cls, user, corpus_id: int, manual_only: bool = True
    ) -> QuerySet:
        """
        Get metadata columns for a corpus with permission check.

        Args:
            user: The requesting user
            corpus_id: The corpus ID (local, not global)
            manual_only: If True, only return manual entry columns (default)

        Returns:
            QuerySet of Column objects ordered by display_order
        """
        from opencontractserver.corpuses.models import Corpus

        corpus = cls.get_or_none(Corpus, corpus_id, user)
        schema = getattr(corpus, "metadata_schema", None)
        if schema is None:
            return Column.objects.none()
        columns = schema.columns.filter(fence(Column, user)).order_by("display_order")
        return columns.filter(is_manual_entry=True) if manual_only else columns

    @classmethod
    def get_document_metadata(
        cls,
        user,
        document_id: int,
        corpus_id: int,
        manual_only: bool = True,
    ) -> QuerySet:
        """
        Get metadata datacells for a single document with permission filtering.

        Args:
            user: The requesting user
            document_id: The document ID (local, not global)
            corpus_id: The corpus ID (local, not global)
            manual_only: If True, only return manual entry datacells (default)

        Returns:
            QuerySet of Datacell objects with related column data
        """
        from opencontractserver.corpuses.models import Corpus

        # Check permissions
        if not cls._compute_effective_permissions(user, document_id, corpus_id)[0]:
            return Datacell.objects.none()

        # Get corpus metadata schema
        try:
            corpus = Corpus.objects.get(pk=corpus_id)
            if not hasattr(corpus, "metadata_schema") or not corpus.metadata_schema:
                return Datacell.objects.none()

            return cls._shown(
                user, corpus.metadata_schema, manual_only, document_id=document_id
            ).select_related("column", "creator")

        except Corpus.DoesNotExist:
            return Datacell.objects.none()

    @classmethod
    def get_documents_metadata_batch(
        cls,
        user,
        document_ids: list[int],
        corpus_id: int,
        manual_only: bool = True,
    ) -> dict[int, list[Datacell]]:
        """
        Get metadata datacells for multiple documents in a single optimized query.

        This method solves the N+1 problem when loading metadata for a grid view.
        Instead of fetching metadata for each document individually, this fetches
        all metadata for all requested documents in one database query.

        Permission model:
        - Membership can supply READ after the corpus gate
        - Only datacells for documents the user can read are returned

        Args:
            user: The requesting user
            document_ids: List of document IDs (local, not global)
            corpus_id: The corpus ID (local, not global)
            manual_only: If True, only return manual entry datacells (default)

        Returns:
            Dict mapping document_id -> list of Datacell objects
        """
        from opencontractserver.corpuses.models import Corpus

        result: dict[int, list[Datacell]] = defaultdict(list)

        if not document_ids:
            return result

        # The corpus decides first, for all documents.
        corpus = cls.get_or_none(Corpus, corpus_id, user)
        schema = getattr(corpus, "metadata_schema", None)
        if schema is None:
            return result

        readable_doc_ids = set(
            covered_documents(user, corpus_id, own=True)
            .filter(pk__in=document_ids)
            .values_list("pk", flat=True)
        )
        if not readable_doc_ids:
            return result

        # Initialize result with empty lists for all readable documents
        # This ensures documents with no datacells are still included in the result
        for doc_id in readable_doc_ids:
            result[doc_id] = []

        # Single query for all datacells with related data
        qs = cls._shown(user, schema, manual_only, document_id__in=readable_doc_ids)

        # Optimize with select_related for efficient joins
        datacells = qs.select_related("column", "document", "creator")

        # Group by document
        for datacell in datacells:
            result[datacell.document_id].append(datacell)

        return result

    @classmethod
    def get_metadata_completion_status(
        cls,
        user,
        document_id: int,
        corpus_id: int,
    ) -> dict | None:
        """
        Get metadata completion status for a document.

        Returns:
            Dict with total_fields, filled_fields, missing_fields, percentage, missing_required
            or None if user doesn't have permission
        """
        from opencontractserver.corpuses.models import Corpus

        # Check permissions
        if not cls._compute_effective_permissions(user, document_id, corpus_id)[0]:
            return None

        try:
            corpus = Corpus.objects.get(pk=corpus_id)
        except Corpus.DoesNotExist:
            return None

        # Check if corpus has metadata schema
        if not hasattr(corpus, "metadata_schema") or not corpus.metadata_schema:
            return {
                "total_fields": 0,
                "filled_fields": 0,
                "missing_fields": 0,
                "percentage": 100.0,
                "missing_required": [],
            }

        # Force evaluation once to avoid multiple queries
        columns = list(cls.get_corpus_metadata_columns(user, corpus_id))
        total_fields = len(columns)

        if total_fields == 0:
            return {
                "total_fields": 0,
                "filled_fields": 0,
                "missing_fields": 0,
                "percentage": 100.0,
                "missing_required": [],
            }

        filled_datacells = cls._shown(
            user,
            corpus.metadata_schema,
            document_id=document_id,
            column__in=columns,  # Not one that was added since they were counted.
        ).exclude(data__value__isnull=True)

        filled_count = filled_datacells.count()
        filled_column_ids = set(filled_datacells.values_list("column_id", flat=True))

        # Find missing required fields (no additional queries - columns already evaluated)
        missing_required = []
        for column in columns:
            if column.id not in filled_column_ids:
                config = column.validation_config or {}
                if config.get("required", False):
                    missing_required.append(column.name)

        percentage = (filled_count / total_fields * 100) if total_fields > 0 else 0

        return {
            "total_fields": total_fields,
            "filled_fields": filled_count,
            "missing_fields": total_fields - filled_count,
            "percentage": percentage,
            "missing_required": missing_required,
        }

    @classmethod
    def check_metadata_mutation_permission(
        cls,
        user,
        document_id: int,
        corpus_id: int,
        permission_type: str = "UPDATE",
        column_id: int | None = None,
    ) -> tuple[bool, str]:
        """Whether ``user`` may set or delete a document's metadata, and if not why.

        ``permission_type`` is "UPDATE" or "DELETE", and ``column_id`` the field it is
        about. The rule is ``corpuses.py::document_record_error``.
        """
        hidden = walled_rows(Column, user).filter(pk=column_id).exists()
        records = cls.values(document_id=document_id, column_id=column_id)
        error = document_record_error(
            user,
            corpus_id,
            document_id,
            PermissionTypes(permission_type),
            None if hidden else records,
        )
        if hidden and not error:
            went_without(user, Column, [column_id])
            error = NO_SUCH_FIELD
        return not error, error

    @classmethod
    def validate_metadata_column(
        cls,
        column_id: int,
        corpus_id: int,
    ) -> tuple[bool, str, Column | None]:
        """
        Validate that a column belongs to the corpus's metadata schema and is manual entry.

        Args:
            column_id: The column ID (local, not global)
            corpus_id: The corpus ID (local, not global)

        Returns:
            Tuple of (is_valid: bool, error_message: str, column: Column | None)
        """
        from opencontractserver.corpuses.models import Corpus

        if not Corpus.objects.filter(pk=corpus_id).exists():
            return False, "Corpus not found", None

        # One answer for both, so that nobody can probe for columns elsewhere.
        column = Column.objects.filter(pk=column_id, fieldset__corpus=corpus_id).first()
        if column is None:
            return False, NO_SUCH_FIELD, None

        # Check it's a manual entry column
        if not column.is_manual_entry:
            return False, "Only manual entry columns can be modified", None

        return True, "", column

    # Valid metadata column data types.
    METADATA_DATA_TYPES = (
        "STRING",
        "TEXT",
        "BOOLEAN",
        "INTEGER",
        "FLOAT",
        "DATE",
        "DATETIME",
        "URL",
        "EMAIL",
        "CHOICE",
        "MULTI_CHOICE",
        "JSON",
    )
    _CHOICE_TYPES = ("CHOICE", "MULTI_CHOICE")

    @classmethod
    def upsert_document_metadata(
        cls,
        *,
        corpus,
        document,
        user,
        column_name: str,
        data_type: str,
        value,
        validation_config: dict | None = None,
    ) -> Datacell:
        """Set a manual metadata value on *document* in *corpus*, creating the
        corpus metadata fieldset and column on demand.

        This is the INTERNAL ingestion entry point (worker upload / pipeline) for
        the same Column/Datacell metadata an end user sets via the
        ``SetMetadataValue`` GraphQL mutation. It does NOT run the request-scoped
        permission gate: callers (e.g. the worker-upload task) operate as the
        corpus owner and have already established that context. The created
        Datacell is ``extract=NULL`` manual metadata, with the value wrapped as
        ``{"value": value}`` and type-validated by ``Datacell.clean()`` against
        the column's ``data_type`` (a mismatch raises ``ValidationError``).

        Returns the created/updated ``Datacell``.
        """
        if data_type not in cls.METADATA_DATA_TYPES:
            raise ValueError(
                f"Invalid metadata data_type {data_type!r}; must be one of "
                f"{', '.join(cls.METADATA_DATA_TYPES)}"
            )

        fieldset = cls._schema_of(corpus, user)

        # Get-or-create the manual-entry metadata column by name in the fieldset.
        # The FIRST writer defines the column's data_type; later values must
        # conform to it (Datacell.clean validates).
        column = Column.objects.filter(
            fieldset=fieldset, name=column_name, is_manual_entry=True
        ).first()
        if column is None:
            column = cls._add_column(
                user,
                fieldset,
                name=column_name,
                data_type=data_type,
                validation_config=validation_config,
            )

        datacell, _created = cls.set_value(user, document, column, value)
        return datacell


def _deletes_field(user, column) -> bool:
    return (
        column.fieldset.corpus_id is not None
        and column.is_manual_entry
        and MetadataService.user_has(column, user, PermissionTypes.DELETE)
        and not MetadataService.is_used_by_extract(column)
        and not MetadataService.require_deletable(column, user)
    )


also_decides(
    "extracts.Column",
    "delete it from the metadata of its corpus, with its values",
    "extracts/services/metadata.py::delete_column",
    _deletes_field,
)

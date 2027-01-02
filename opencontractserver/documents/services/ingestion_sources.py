"""Where documents come from: crawlers, feeds and other sources that somebody has named."""

from __future__ import annotations

import logging
from typing import Any

from django.db import IntegrityError, transaction

from opencontractserver.documents.models import IngestionSource
from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization.other_rules import also_decides
from opencontractserver.shared.services.authorization.roles import own_row, owns
from opencontractserver.shared.services.conventions import ServiceResult
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

logger = logging.getLogger(__name__)


class IngestionSourceService(BaseService):
    """A source belongs to whoever made it, and nobody else uses or changes it. It may hold
    references to credentials, so that goes for administrators too."""

    NOT_FOUND = "Ingestion source not found"

    @staticmethod
    def _own(
        user: Any, source_pk: Any, action: PermissionTypes
    ) -> IngestionSource | None:
        return own_row(IngestionSource.objects.all(), source_pk, user, action)

    @classmethod
    def for_upload(cls, user: Any, source_pk: Any) -> IngestionSource | None:
        """The source to name in the history of a document that ``user`` uploads."""
        return cls._own(user, source_pk, PermissionTypes.UPDATE)

    @classmethod
    def create(
        cls, user: Any, *, name: str, source_type: str, config: Any = None
    ) -> ServiceResult[IngestionSource]:
        """A new source. Nobody has two with the same name."""
        # The constraint decides: another request could take the name after a check.
        try:
            with transaction.atomic():
                source = IngestionSource.objects.create(
                    name=name,
                    source_type=source_type,
                    config=config or {},
                    creator=user,
                )
        except IntegrityError as exc:
            logger.debug("IntegrityError on create, falling back to error: %s", exc)
            return ServiceResult.failure(cls._taken(name))
        set_permissions_for_obj_to_user(
            user, source, [PermissionTypes.CRUD], is_new=True
        )
        return ServiceResult.success(source)

    @classmethod
    def update(
        cls, user: Any, source_pk: Any, **changes: Any
    ) -> ServiceResult[IngestionSource]:
        """Change these fields. One that is ``None`` stays as it is, so ``config={}``
        empties the configuration."""
        source = cls._own(user, source_pk, PermissionTypes.UPDATE)
        if source is None:
            return ServiceResult.failure(cls.NOT_FOUND)
        given = {field: value for field, value in changes.items() if value is not None}
        for field, value in given.items():
            setattr(source, field, value)
        if given:
            try:
                with transaction.atomic():
                    source.save(update_fields=list(given))
            except IntegrityError as exc:
                logger.debug("IntegrityError on update, name conflict: %s", exc)
                return ServiceResult.failure(cls._taken(source.name))
        return ServiceResult.success(source)

    @staticmethod
    def _taken(name: str) -> str:
        return f"An ingestion source named '{name}' already exists"

    @classmethod
    def delete(cls, user: Any, source_pk: Any) -> ServiceResult[None]:
        """Its documents stay, and their history names no source any more."""
        source = cls._own(user, source_pk, PermissionTypes.DELETE)
        if source is None:
            return ServiceResult.failure(cls.NOT_FOUND)
        source.delete()
        return ServiceResult.success(None)


also_decides(
    "documents.IngestionSource",
    "upload from it, change it and delete it",
    "documents/services/ingestion_sources.py::_own",
    lambda user, source: owns(user, source, PermissionTypes.UPDATE),
)

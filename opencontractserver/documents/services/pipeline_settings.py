"""Who changes the settings of the processing pipeline, and the credentials in them."""

from __future__ import annotations

from typing import Any

from opencontractserver.documents.models import PipelineSettings
from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization.roles import administers
from opencontractserver.shared.services.conventions import ServiceResult
from opencontractserver.types.enums import PermissionTypes


class PipelineSettingsService(BaseService):
    @classmethod
    def for_change(
        cls, user: Any, *, to: str, action: PermissionTypes = PermissionTypes.UPDATE
    ) -> ServiceResult[PipelineSettings]:
        """The settings of this installation, for whoever administers it.

        ``to`` says in the answer what was refused: "update component secrets".
        """
        if not administers(user, PipelineSettings, action):
            return ServiceResult.failure(f"Only superusers can {to}.")
        return ServiceResult.success(PipelineSettings.get_instance())

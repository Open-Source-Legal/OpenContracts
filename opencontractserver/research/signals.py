"""Keeps closed reports closed when the source that closed them is deleted."""

from django.apps import apps
from django.db.models.signals import pre_delete


def _source_deleted(sender, instance, **kwargs):
    from opencontractserver.research.services.research_reports import (
        ResearchReportService,
    )

    ResearchReportService.keep_closed(instance)


def connect() -> None:
    from opencontractserver.research.models import ResearchReport

    for label in ResearchReport.SOURCE_RECORD_OF:
        pre_delete.connect(
            _source_deleted,
            sender=apps.get_model(label),
            dispatch_uid=f"research.source_deleted.{label}",
        )

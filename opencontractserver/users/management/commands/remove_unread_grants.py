"""Delete stored grants that no access rule reads.

Imports used to write up to seven grants for each annotation, relationship and label.
Those rows change nothing about access. The ones in the generic grant tables also
stayed behind when their object was deleted.
"""

from __future__ import annotations

from collections.abc import Iterator

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand
from django.db.models import QuerySet
from walls.models import GroupObjectPermission, UserObjectPermission

from opencontractserver.constants.permissioning import UNREAD_GRANT_BATCH_SIZE
from opencontractserver.shared.services.authorization.policies import (
    POLICIES,
    takes_grants,
)
from opencontractserver.shared.services.authorization.standard import grant_table


def unread_grants() -> Iterator[tuple[str, QuerySet]]:
    """The grants that no rule reads, by model and table.

    Access checks look in a model's own tables only, so a generic grant is never read.
    Those of other installed packages are left alone. Those of a model that no longer
    exists are not.
    """
    for kind in ContentType.objects.order_by("app_label", "model"):
        model = kind.model_class()
        if model is None or model.__module__.startswith("opencontractserver."):
            for generic in (UserObjectPermission, GroupObjectPermission):
                rows = generic.objects.filter(content_type=kind)
                yield f"{kind.app_label}.{kind.model}", rows
    for label in sorted(POLICIES):
        model = apps.get_model(label)
        if takes_grants(model):
            continue
        for groups in (False, True):
            table = grant_table(model, groups=groups)
            if table is not None:
                yield label, table.objects.all()


def delete_in_batches(rows: QuerySet) -> int:
    """Each batch commits by itself, so an interrupted run keeps what it has done."""
    deleted = last = 0
    keys = rows.order_by("pk").values_list("pk", flat=True)
    while batch := list(keys.filter(pk__gt=last)[:UNREAD_GRANT_BATCH_SIZE]):
        deleted += rows.filter(pk__gt=last, pk__lte=batch[-1]).delete()[0]
        last = batch[-1]
    return deleted


class Command(BaseCommand):
    help = (
        "Delete stored grants that no access rule reads. Access does not change, so "
        "the audit trail has no entry for them."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true", help="Only count what would be deleted."
        )

    def handle(self, *args, dry_run, **options):
        total = 0
        for label, rows in unread_grants():
            count = rows.count() if dry_run else delete_in_batches(rows)
            total += count
            if count:
                self.stdout.write(f"{label}: {count} in {rows.model._meta.db_table}")
        verb = "would be deleted" if dry_run else "deleted"
        self.stdout.write(self.style.SUCCESS(f"{total} unread grants {verb}."))

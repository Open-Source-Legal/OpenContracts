"""Delete old entries of the audit trail. Nothing else does.

``--action`` can be given several times, for instance to keep refusals for years and drop
the grants that every upload adds::

    manage.py prune_audit_trail --older-than-days 365 --action grant
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.utils import timezone
from walls.models import AuditEvent

from opencontractserver.constants.permissioning import (
    AUDIT_ACTIONS,
    AUDIT_MAINTENANCE,
    AUDIT_PRUNE_BATCH_SIZE,
    AUDIT_PRUNED,
)
from opencontractserver.shared.db_portability import POSTGRESQL


class Command(BaseCommand):
    help = "Delete entries of the audit trail that are older than some days."

    def add_arguments(self, parser):
        parser.add_argument("--older-than-days", type=int, required=True)
        parser.add_argument(
            "--action",
            action="append",
            choices=[*AuditEvent.Action.values, *AUDIT_ACTIONS],
            help="Only entries of this kind. All of them if left out.",
        )
        parser.add_argument(
            "--dry-run", action="store_true", help="Only count what would be deleted."
        )

    def handle(self, *args, older_than_days, action, dry_run, **options):
        if older_than_days < 1:
            raise CommandError("--older-than-days takes at least 1.")
        before = timezone.now() - timedelta(days=older_than_days)
        old = AuditEvent.objects.filter(created_at__lt=before)
        if action:
            old = old.filter(action__in=action)
        if dry_run:
            self.stdout.write(f"{old.count()} entries would be deleted.")
            return
        deleted = self.delete(old, {"before": before.isoformat(), "actions": action})
        self.stdout.write(self.style.SUCCESS(f"{deleted} entries deleted."))

    def delete(self, old, what: dict[str, Any]) -> int:
        """Each batch commits by itself, so an interrupted run keeps what it has done. So
        each leaves an entry that says what is gone."""
        deleted = 0
        keys = old.order_by("pk").values_list("pk", flat=True)
        while batch := list(keys[:AUDIT_PRUNE_BATCH_SIZE]):
            with transaction.atomic():
                if connection.vendor == POSTGRESQL:
                    with connection.cursor() as cursor:
                        cursor.execute(
                            "SELECT set_config(%s, 'on', true)", [AUDIT_MAINTENANCE]
                        )
                gone = AuditEvent.objects.filter(pk__in=batch).delete()[0]
                AuditEvent.objects.create(
                    action=AUDIT_PRUNED, detail={**what, "entries": gone}
                )
            deleted += gone
        return deleted

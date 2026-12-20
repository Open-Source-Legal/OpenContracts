"""Read-only preflight for the one-corpus-per-document constraint."""

from django.contrib.postgres.aggregates import ArrayAgg
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count

from opencontractserver.documents.models import DocumentPath


class Command(BaseCommand):
    help = "Report document IDs linked to multiple corpuses, including historical and deleted paths."

    def handle(self, **options):
        conflicts = (
            DocumentPath._base_manager.values("document_id")
            .annotate(
                total=Count("corpus_id", distinct=True),
                corpuses=ArrayAgg("corpus_id", distinct=True, order_by="corpus_id"),
            )
            .filter(total__gt=1)
            .order_by("document_id")
        )
        count = 0
        for count, row in enumerate(conflicts.iterator(), 1):
            self.stdout.write(
                f"Document {row['document_id']} in corpuses {row['corpuses']}"
            )
        if count:
            raise CommandError(f"{count} document records require review.")
        self.stdout.write("No cross-corpus document records found.")

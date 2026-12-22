"""Bring rows in private corpuses back in line with their corpus.

Earlier releases left some rows public after a corpus was closed: older
document versions, trash, extracts and analyses. The command reports them and,
with ``--apply``, closes them. It cannot tell such a row from a document that
was uploaded to a private corpus as public on purpose, so review the report
first and use ``--corpus`` to choose.

    python manage.py reconcile_corpus_visibility
    python manage.py reconcile_corpus_visibility --apply --corpus 12 --corpus 40
"""

from django.core.management.base import BaseCommand
from django.db import transaction

from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import CorpusVisibilityService


class Command(BaseCommand):
    help = "Report or close rows that are still public in a private corpus."

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply", action="store_true", help="Save the changes that are reported."
        )
        parser.add_argument(
            "--corpus",
            type=int,
            action="append",
            help="Only this corpus ID. Repeat for more than one.",
        )

    def handle(self, *args, **options):
        corpuses = Corpus.objects.all()
        if options["corpus"]:
            corpuses = corpuses.filter(pk__in=options["corpus"])
        total = 0
        for corpus in corpuses.filter(is_public=False).order_by("pk").iterator():
            with transaction.atomic():
                changed = CorpusVisibilityService.retract(corpus)
                transaction.set_rollback(not options["apply"])
            if changed:
                total += changed
                self.stdout.write(f"Corpus {corpus.pk}: {changed} row(s)")
        self.stdout.write(
            f"{'Closed' if options['apply'] else 'Found'} {total} public row(s) "
            "in private corpuses."
        )
        # Forks used to take over their source's public flag.
        forks = corpuses.filter(is_public=True, parent__isnull=False).order_by("pk")
        for pk in forks.values_list("pk", flat=True):
            self.stdout.write(f"Corpus {pk} is a public fork. Its owner can close it.")

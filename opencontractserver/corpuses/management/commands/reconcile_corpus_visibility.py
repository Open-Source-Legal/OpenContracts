"""Close rows that earlier releases left public when a corpus was closed.

In a private corpus these are document versions, trash, extracts and analyses.
In a public corpus they are documents in the trash. The command can't tell such
a row from a document that was uploaded to a private corpus as public on
purpose, so review the report first and use ``--corpus`` to choose. Uploads
without a corpus go to a personal corpus, which is skipped unless it is named.

    python manage.py reconcile_corpus_visibility
    python manage.py reconcile_corpus_visibility --apply --corpus 12 --corpus 40
"""

from django.core.management.base import BaseCommand
from django.db import transaction

from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import CorpusVisibilityService


class Command(BaseCommand):
    help = "Report or close rows that a corpus no longer makes public."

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
        if options["corpus"]:
            corpuses = Corpus.objects.filter(pk__in=options["corpus"])
        else:
            corpuses = Corpus.objects.filter(is_personal=False)
        current = Corpus.objects.all()
        if options["apply"]:
            current = current.select_for_update(no_key=True)
        total = 0
        for pk in list(corpuses.order_by("pk").values_list("pk", flat=True)):
            with transaction.atomic():
                # Read again: its owner can publish or close it during the run.
                corpus = current.filter(pk=pk).first()
                if corpus is None:
                    continue
                total += self.report(corpus)
                if options["apply"]:
                    CorpusVisibilityService.retract(corpus)
        self.stdout.write(f"{'Closed' if options['apply'] else 'Found'} {total} row(s)")
        # Forks used to take over their source's public flag.
        forks = corpuses.filter(is_public=True, parent__isnull=False).order_by("pk")
        for pk in forks.values_list("pk", flat=True):
            self.stdout.write(f"Corpus {pk} is a public fork. Its owner can close it.")

    def report(self, corpus):
        """Print what is public in ``corpus`` and shouldn't be. Return the count."""
        documents, *others = CorpusVisibilityService.rows_to_close(corpus)
        document_ids = list(documents.order_by("pk").values_list("pk", flat=True))
        counts = {"Document": len(document_ids)}
        counts.update({rows.model.__name__: rows.count() for rows in others})
        total = sum(counts.values())
        if total:
            found = ", ".join(f"{n} {name}" for name, n in counts.items() if n)
            self.stdout.write(
                f"Corpus {corpus.pk} '{corpus.title}' of {corpus.creator}: {found}"
            )
        if document_ids:
            self.stdout.write(f"  Documents: {', '.join(map(str, document_ids))}")
        return total

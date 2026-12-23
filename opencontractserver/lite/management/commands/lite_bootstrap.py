from django.core.management.base import BaseCommand

from opencontractserver.lite.bootstrap import bootstrap_database


class Command(BaseCommand):
    help = (
        "Create the lite profile's SQLite database (schema from the models "
        "plus seed data), or migrate an existing one."
    )

    def handle(self, *args, **options):
        created = bootstrap_database()
        self.stdout.write(
            self.style.SUCCESS(
                "Lite database created." if created else "Lite database is up to date."
            )
        )

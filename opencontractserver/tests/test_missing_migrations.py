"""The migrations describe the models as they are."""

from io import StringIO

from django.core.management import call_command
from django.test import TestCase


class MissingMigrationsTests(TestCase):
    def test_every_change_of_a_model_has_its_migration(self):
        """Texts count as well: Django keeps them in the state of the migrations."""
        output = StringIO()
        try:
            call_command("makemigrations", check=True, dry_run=True, stdout=output)
        except SystemExit:
            self.fail(f"Run makemigrations and commit the result:\n{output.getvalue()}")

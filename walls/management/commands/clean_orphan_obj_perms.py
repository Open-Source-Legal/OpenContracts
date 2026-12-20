from django.core.management.base import BaseCommand

from walls.utils import clean_orphan_obj_perms


class Command(BaseCommand):
    help = "Removes generic object permissions whose target object no longer exists."

    def add_arguments(self, parser):
        parser.add_argument(
            "--batch-size", type=int, help="Rows to scan per batch (default 1000)."
        )
        parser.add_argument(
            "--max-batches", type=int, help="Stop after this many batches."
        )
        parser.add_argument(
            "--max-duration-secs", type=int, help="Stop after this many seconds."
        )
        parser.add_argument(
            "--skip-batches",
            type=int,
            default=0,
            help="Batches to skip before starting, to resume an earlier run.",
        )

    def handle(self, **options):
        kwargs = {
            name: options[name]
            for name in ("batch_size", "max_batches", "max_duration_secs")
            if options[name] is not None
        }
        if options["skip_batches"] > 0:
            kwargs["skip_batches"] = options["skip_batches"]
        removed = clean_orphan_obj_perms(**kwargs)
        if options["verbosity"] > 0:
            self.stdout.write(
                "Removed %d object permission entries with no targets" % removed
            )

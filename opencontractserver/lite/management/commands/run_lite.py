from daphne.endpoints import build_endpoint_description_strings
from daphne.server import Server
from django.core.management.base import BaseCommand

from opencontractserver.constants.lite import LITE_DEFAULT_HOST, LITE_DEFAULT_PORT
from opencontractserver.lite.bootstrap import bootstrap_database
from opencontractserver.lite.views import frontend_dir
from opencontractserver.lite.worker import start_embedded_worker


class Command(BaseCommand):
    help = (
        "Run OpenContracts as one process: bootstrap the SQLite database, "
        "start the in-process task worker and serve HTTP + WebSockets."
    )

    def add_arguments(self, parser):
        parser.add_argument("--host", default=LITE_DEFAULT_HOST)
        parser.add_argument("--port", type=int, default=LITE_DEFAULT_PORT)
        parser.add_argument(
            "--no-worker",
            action="store_true",
            help="Serve without the in-process task worker (uploads stay queued).",
        )

    def handle(self, *args, **options):
        from config.asgi import application

        bootstrap_database()

        if not (frontend_dir() / "index.html").exists():
            self.stdout.write(
                self.style.WARNING(
                    f"No frontend build at {frontend_dir()}; serving "
                    "the API and admin only. Build it with 'yarn build' in "
                    "frontend/ or set OC_LITE_FRONTEND_DIR."
                )
            )

        if not options["no_worker"]:
            start_embedded_worker()

        host, port = options["host"], options["port"]
        self.stdout.write(
            self.style.SUCCESS(
                f"OpenContracts (lite) listening on http://{host}:{port}"
            )
        )
        Server(
            application=application,
            endpoints=build_endpoint_description_strings(host=host, port=port),
            server_name="OpenContracts Lite",
        ).run()

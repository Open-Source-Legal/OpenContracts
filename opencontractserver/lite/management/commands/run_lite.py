import contextlib
import os
import socket
import sys
import threading

from daphne.endpoints import build_endpoint_description_strings
from daphne.server import Server, reactor
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from opencontractserver.constants.lite import LITE_DEFAULT_HOST, LITE_DEFAULT_PORT
from opencontractserver.lite.bootstrap import bootstrap_database
from opencontractserver.lite.instance import DataDirectoryInUse, lock_data_directory
from opencontractserver.lite.recovery import recover_interrupted_work
from opencontractserver.lite.seeds import superuser_exists
from opencontractserver.lite.views import frontend_dir
from opencontractserver.lite.worker import (
    start_embedded_worker,
    stop_embedded_worker,
)


def _require_free_port(host: str, port: int) -> None:
    """Fail before any work is done when the server could not listen anyway."""
    try:
        family, kind, protocol, _, address = socket.getaddrinfo(
            host, port, type=socket.SOCK_STREAM
        )[0]
        with socket.socket(family, kind, protocol) as probe:
            if os.name == "posix":
                # As the server will: ignore connections in TIME_WAIT. On
                # Windows the option would let the probe share a busy port.
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(address)
    except OSError as exc:
        raise CommandError(f"Cannot listen on {host}:{port}: {exc}") from exc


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
        parser.add_argument(
            "--stop-with-stdin",
            action="store_true",
            help="Stop when standard input closes. For a parent process, such as "
            "the desktop shell: it works on every platform, and also when the "
            "parent crashes.",
        )

    def handle(self, *args, **options):
        from config.asgi import application

        host, port = options["host"], options["port"]
        data_dir = getattr(settings, "LITE_DATA_DIR")
        _require_free_port(host, port)
        try:
            lock = lock_data_directory(data_dir)
        except DataDirectoryInUse as exc:
            raise CommandError(str(exc)) from exc

        # Some exports write to a relative path, and the installation may be
        # read-only (a container image, an installed desktop app).
        with lock, contextlib.chdir(data_dir):
            bootstrap_database()
            self._warn_about_missing_parts()
            if not options["no_worker"]:
                recover_interrupted_work()
                start_embedded_worker()
            try:
                self._serve(
                    application,
                    host,
                    port,
                    stop_with_stdin=options["stop_with_stdin"],
                )
            finally:
                stop_embedded_worker()

    def _warn_about_missing_parts(self) -> None:
        if not superuser_exists():
            self.stdout.write(
                self.style.WARNING(
                    "There is no administrator account, so nobody can sign in "
                    "yet. Restart with DJANGO_SUPERUSER_USERNAME and "
                    "DJANGO_SUPERUSER_PASSWORD set to create one."
                )
            )
        if not (frontend_dir() / "index.html").exists():
            self.stdout.write(
                self.style.WARNING(
                    f"No frontend build at {frontend_dir()}; serving "
                    "the API and admin only. Build it with 'yarn build' in "
                    "frontend/ or set OC_LITE_FRONTEND_DIR."
                )
            )

    def _serve(
        self, application, host: str, port: int, *, stop_with_stdin: bool
    ) -> None:
        """Serve until the process is told to stop."""

        def announce() -> None:
            # Daphne calls this whether or not it could listen.
            if server.listening_addresses:
                self.stdout.write(
                    self.style.SUCCESS(
                        f"OpenContracts (lite) listening on http://{host}:{port}"
                    )
                )

        server = Server(
            application=application,
            endpoints=build_endpoint_description_strings(host=host, port=port),
            server_name="OpenContracts Lite",
            ready_callable=announce,
        )
        if stop_with_stdin:

            def stop_at_end_of_input() -> None:
                sys.stdin.buffer.read()
                reactor.callFromThread(server.stop)

            threading.Thread(target=stop_at_end_of_input, daemon=True).start()
        server.run()
        if not server.listening_addresses:
            raise CommandError(f"Could not listen on {host}:{port}.")

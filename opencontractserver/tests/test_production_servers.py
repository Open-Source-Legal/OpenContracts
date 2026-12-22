"""Run Daphne and gunicorn as production does, against the test database."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.conf import settings
from django.db import connection
from django.test import TransactionTestCase

BOOT_TIMEOUT_SECONDS = 120
CLIENTS = 12
REQUESTS = 72
WEB_THREADS = 4
# Loading the app reads PipelineSettings when it is not cached. The main thread
# then holds that one connection for as long as the process runs.
BOOT_CONNECTIONS = 1


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Server:
    """One server process, whose database connections are labelled ``name``."""

    def __init__(self, name: str, command: list[str], port: int, **env: str):
        self.name = name
        self.url = f"http://127.0.0.1:{port}"
        self.log = tempfile.TemporaryFile()
        db = connection.settings_dict
        self.process = subprocess.Popen(
            command,
            cwd=settings.ROOT_DIR,
            stdout=self.log,
            stderr=subprocess.STDOUT,
            env={
                **os.environ,
                "DJANGO_SETTINGS_MODULE": (
                    "opencontractserver.tests.production_server_settings"
                ),
                "DATABASE_URL": (
                    f"postgres://{db['USER']}:{db['PASSWORD']}"
                    f"@{db['HOST']}:{db['PORT']}/{db['NAME']}"
                ),
                "DATABASE_SSL_MODE": "disable",
                # What docs/sample_env_files/backend/production/django.env sets.
                "CONN_MAX_AGE": "60",
                "DJANGO_SECRET_KEY": settings.SECRET_KEY,
                "DJANGO_ADMIN_URL": "admin/",
                "DJANGO_ALLOWED_HOSTS": "127.0.0.1",
                "RATELIMIT_DISABLE": "True",
                "PGAPPNAME": name,
                **env,
            },
        )

    def get(self, path: str, **headers: str) -> int:
        """Status of a GET that does not follow redirects."""

        class KeepRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None

        request = urllib.request.Request(self.url + path, headers=headers)
        try:
            opener = urllib.request.build_opener(KeepRedirect)
            with opener.open(request, timeout=30) as response:
                return response.status
        except urllib.error.HTTPError as error:
            return error.code

    def count_corpuses(self, _=None) -> int:
        """One GraphQL request that queries the database."""
        request = urllib.request.Request(
            f"{self.url}/graphql/",
            data=json.dumps({"query": "{ corpuses { totalCount } }"}).encode(),
            headers={
                "Content-Type": "application/json",
                "X-Forwarded-Proto": "https",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)["data"]["corpuses"]["totalCount"]

    def burst(self) -> None:
        with ThreadPoolExecutor(CLIENTS) as clients:
            answers = list(clients.map(self.count_corpuses, range(REQUESTS)))
        assert answers == [0] * REQUESTS

    def connections(self) -> set[int]:
        """Backend pids of the database connections this server holds open."""
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pid FROM pg_stat_activity"
                " WHERE datname = current_database() AND application_name = %s",
                [self.name],
            )
            return {pid for (pid,) in cursor.fetchall()}

    def wait_until_ready(self) -> None:
        deadline = time.monotonic() + BOOT_TIMEOUT_SECONDS
        while time.monotonic() < deadline and self.process.poll() is None:
            try:
                if self.get("/api/health/", **{"X-Forwarded-Proto": "https"}) == 200:
                    return
            except OSError:
                time.sleep(0.25)
        self.log.seek(0)
        output = self.log.read().decode(errors="replace")[-4000:]
        raise RuntimeError(f"{self.name} did not start:\n{output}")

    def stop(self) -> None:
        self.process.send_signal(signal.SIGTERM)
        try:
            self.process.wait(20)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.log.close()


@pytest.mark.serial
class ProductionServerTests(TransactionTestCase):
    daphne: Server
    gunicorn: Server

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        daphne_port, web_port = _free_port(), _free_port()
        cls.daphne = Server(
            "oc-test-daphne",
            [
                *[sys.executable, "-m", "daphne", "-b", "127.0.0.1"],
                *["-p", str(daphne_port), "config.asgi:application"],
            ],
            daphne_port,
        )
        cls.addClassCleanup(cls.daphne.stop)
        cls.gunicorn = Server(
            "oc-test-gunicorn",
            ["bash", "compose/production/django/start-web"],
            web_port,
            WEB_PORT=str(web_port),
            WEB_CONCURRENCY="1",
            WEB_THREADS=str(WEB_THREADS),
        )
        cls.addClassCleanup(cls.gunicorn.stop)
        # Both were started first, so they boot at the same time.
        cls.daphne.wait_until_ready()
        cls.gunicorn.wait_until_ready()

    def test_daphne_closes_the_connection_of_each_http_request(self):
        self.daphne.burst()

        # Django closes the connection just after it has sent the response.
        deadline = time.monotonic() + 5
        while (
            len(self.daphne.connections()) > BOOT_CONNECTIONS
            and time.monotonic() < deadline
        ):
            time.sleep(0.05)
        self.assertLessEqual(len(self.daphne.connections()), BOOT_CONNECTIONS)

    def test_gunicorn_reuses_one_connection_per_thread(self):
        self.gunicorn.burst()
        used = self.gunicorn.connections()
        self.gunicorn.burst()
        used |= self.gunicorn.connections()

        self.assertTrue(used)
        self.assertLessEqual(len(used), WEB_THREADS + BOOT_CONNECTIONS)

    def test_gunicorn_trusts_the_proxy_about_https(self):
        """Otherwise every request behind Traefik redirects to itself."""
        self.assertEqual(self.gunicorn.get("/api/health/"), 301)
        self.assertEqual(
            self.gunicorn.get("/api/health/", **{"X-Forwarded-Proto": "https"}), 200
        )

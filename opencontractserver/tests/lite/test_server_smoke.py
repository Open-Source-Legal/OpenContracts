"""End to end: one ``run_lite`` process, no PostgreSQL, Redis or sidecars.

Starts the real server on an empty data directory and drives it over HTTP and
a WebSocket the way the frontend does: log in, upload a PDF, wait for the
in-process worker to parse and embed it, search it, and receive the
"document processed" push.
"""

import asyncio
import base64
import contextlib
import io
import json
import re
import sqlite3
import sys
import tempfile
import time
import unittest
import urllib.error
import zipfile
from pathlib import Path
from typing import Any

from django.test import SimpleTestCase

from config.websocket.middleware import WS_AUTH_SUBPROTOCOL
from opencontractserver.constants.lite import LITE_DATABASE_FILENAME
from opencontractserver.tests.lite import requires_sqlite
from opencontractserver.tests.lite.server import (
    PROCESSING_TIMEOUT_SECONDS,
    SAMPLE_PDF,
    SHUTDOWN_TIMEOUT_SECONDS,
    LiteServer,
    free_port,
)
from opencontractserver.tests.lite.test_bootstrap import REPO_ROOT, run_manage

pytestmark = requires_sqlite

# Beat sends its due tasks at startup and every 30 seconds after.
_BEAT_TIMEOUT_SECONDS = 90


class LiteServerSmokeTests(SimpleTestCase):
    _tmp: tempfile.TemporaryDirectory
    server: LiteServer

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        try:
            import warp_ingest.ingestor.pdf_ingestor  # noqa: F401
        except Exception as exc:
            raise unittest.SkipTest(f"warp-ingest unavailable: {exc}") from exc

        cls._tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.server = LiteServer(Path(cls._tmp.name))
        cls.server.start()
        cls.addClassCleanup(cls.server.stop)

    def test_upload_is_parsed_embedded_and_searchable(self):
        corpus_id = self.server.create_corpus()
        document_id = self.server.upload(corpus_id, "Smoke document")
        document = self.server.wait_until_processed(document_id)
        self.assertEqual(document["processingStatus"], "COMPLETED")
        self.assertGreater(document["pageCount"], 0)

        annotations = self.server.graphql(
            """query($d:ID!,$c:ID!){annotations(documentId:$d, corpusId:$c,
                 structural:true, first:1){totalCount edges{node{rawText}}}}""",
            {"d": document_id, "c": corpus_id},
        )["annotations"]
        self.assertGreater(annotations["totalCount"], 0)
        phrase = annotations["edges"][0]["node"]["rawText"].split()[0]

        # Embeddings are written by follow-up tasks on the same worker.
        self.server.wait_for(
            lambda: self.server.graphql(
                """query($q:String!,$c:ID){semanticSearch(query:$q, corpusId:$c,
                     limit:3){similarityScore annotation{rawText}}}""",
                {"q": phrase, "c": corpus_id},
            )["semanticSearch"],
            PROCESSING_TIMEOUT_SECONDS,
            "make the document searchable by meaning",
        )

        text_hits = self.server.graphql(
            "query($t:String!){discoverAnnotations(textSearch:$t, limit:3){rawText}}",
            {"t": phrase},
        )["discoverAnnotations"]
        self.assertTrue(text_hits)

    def test_plain_text_is_split_into_sentences(self):
        """Needs the spaCy model that requirements/lite.txt installs."""
        corpus_id = self.server.create_corpus()
        document_id = self.server.upload(
            corpus_id,
            "Note",
            b"The tenant pays rent monthly. The landlord repairs the roof.",
            "note.txt",
        )
        self.server.wait_until_processed(document_id)
        found = self.server.graphql(
            """query($d:ID!,$c:ID!){annotations(documentId:$d, corpusId:$c,
                 structural:true){edges{node{rawText}}}}""",
            {"d": document_id, "c": corpus_id},
        )["annotations"]["edges"]
        self.assertIn(
            "The tenant pays rent monthly.",
            [edge["node"]["rawText"].strip() for edge in found],
        )

    def test_a_zip_import_reports_that_it_finished(self):
        """The server reads the result in the process its worker runs in."""
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("notes/rent.txt", "The tenant pays rent monthly.")
        started = self.server.graphql(
            """mutation($file:String!,$corpus:ID){
                 uploadDocumentsZip(base64FileString:$file, makePublic:false,
                   addToCorpusId:$corpus){ok message jobId}}""",
            {
                "file": base64.b64encode(archive.getvalue()).decode(),
                "corpus": self.server.create_corpus(),
            },
        )["uploadDocumentsZip"]
        self.assertTrue(started["ok"], started["message"])

        def finished() -> dict | None:
            status = self.server.graphql(
                """query($job:String!){bulkDocumentUploadStatus(jobId:$job){
                     completed success processedFiles errors}}""",
                {"job": started["jobId"]},
            )["bulkDocumentUploadStatus"]
            return status if status["completed"] else None

        status = self.server.wait_for(
            finished, PROCESSING_TIMEOUT_SECONDS, "report the import as finished"
        )
        self.assertEqual(
            status,
            {"completed": True, "success": True, "processedFiles": 1, "errors": []},
        )

    def test_files_open_only_through_the_url_the_api_hands_out(self):
        document_id = self.server.upload(None, "Private document")
        document = self.server.wait_until_processed(document_id)
        url = document["pdfFile"]
        path = url[url.index("/media/") :]
        with self.server.open(path) as response:
            self.assertEqual(response.read(), SAMPLE_PDF.read_bytes())
        with self.assertRaises(urllib.error.HTTPError) as refused:
            self.server.open(path.partition("?")[0])
        refused.exception.close()
        self.assertEqual(refused.exception.code, 403)

    def test_the_administrator_can_accept_the_terms(self):
        """Saves the account, which its name "admin" used to prevent."""
        accepted = self.server.graphql("mutation{acceptCookieConsent{ok}}")
        self.assertTrue(accepted["acceptCookieConsent"]["ok"])

    def test_worker_thread_pushes_notifications_over_the_websocket(self):
        try:
            import websockets
        except ImportError:
            self.skipTest("websockets client library not installed")

        async def scenario() -> list[str]:
            url = f"ws://127.0.0.1:{self.server.port}/ws/notification-updates/"
            received: list[str] = []
            subprotocols: Any = [WS_AUTH_SUBPROTOCOL, self.server.token]
            async with websockets.connect(url, subprotocols=subprotocols) as connection:
                await asyncio.to_thread(self.server.upload, None, "Pushed document")
                deadline = time.monotonic() + PROCESSING_TIMEOUT_SECONDS
                while time.monotonic() < deadline:
                    frame = json.loads(
                        await asyncio.wait_for(
                            connection.recv(), PROCESSING_TIMEOUT_SECONDS
                        )
                    )
                    received.append(frame.get("type"))
                    if frame.get("type") == "NOTIFICATION_CREATED":
                        break
            return received

        self.assertIn(
            "NOTIFICATION_CREATED", asyncio.run(scenario()), self.server.log()
        )

    def test_periodic_tasks_reach_the_worker(self):
        """Beat and the worker share one in-memory broker only if they share
        one process: a forked beat would schedule tasks nobody consumes."""
        scheduled = "process_pending_ingestion_operations"
        self.server.wait_for(
            lambda: re.search(
                rf"Task \S*{scheduled}\[[^\]]+\] succeeded",
                self.server.log_path.read_text(),
            ),
            _BEAT_TIMEOUT_SECONDS,
            "run a periodic task",
        )
        # The schedule is the one in the database, which the Django admin edits.
        with contextlib.closing(
            sqlite3.connect(self.server.data_dir / LITE_DATABASE_FILENAME)
        ) as db:
            names = {
                name.rpartition(".")[2]
                for (name,) in db.execute(
                    "SELECT task FROM django_celery_beat_periodictask"
                )
            }
        self.assertIn(scheduled, names)

    def test_server_is_a_single_process(self):
        pid = self.server.process.pid
        children = Path(f"/proc/{pid}/task/{pid}/children")
        if not children.exists():
            self.skipTest("needs Linux /proc")
        self.assertEqual(children.read_text().split(), [])

    def test_frontend_routes_and_runtime_config(self):
        with self.server.open("/env-config.js") as response:
            self.assertIn(
                "REACT_APP_API_ROOT_URL = window.location.origin",
                response.read().decode(),
            )
        with self.server.open("/corpuses") as response:
            self.assertIn(b"no frontend build was found", response.read())

    def test_the_policy_allows_what_the_frontend_does(self):
        """Only here does Django serve the page, so only here does its policy decide
        what the page may do. A viewer it stops shows an error or nothing."""
        with self.server.open("/corpuses") as response:
            policy = response.headers["Content-Security-Policy"]
        directives = {
            name: sources
            for name, *sources in map(str.split, filter(None, policy.split(";")))
        }
        constants = REPO_ROOT / "frontend/src/assets/configurations/constants.ts"
        tiles = re.search(
            r'MAP_TILE_URL_TEMPLATE =\s+"(https://)\{s\}(\.[^/"]+)',
            constants.read_text(encoding="utf-8"),
        )
        assert tiles is not None, "constants.ts no longer says where tiles are from"
        for purpose, directive, source in (
            ("PDFs from the browser's copy", "connect-src", "blob:"),
            ("the Word viewer's WebAssembly", "script-src", "'wasm-unsafe-eval'"),
            ("the map's tiles", "img-src", "*".join(tiles.groups())),
        ):
            with self.subTest(purpose):
                self.assertIn(source, directives[directive])
                self.assertIn("'self'", directives[directive])
        self.assertNotIn("'unsafe-eval'", directives["script-src"])

    def test_a_second_server_on_the_same_data_is_refused(self):
        """It would run the first one's unfinished work a second time."""
        second = run_manage(
            self.server.data_dir, "run_lite", "--port", str(free_port())
        )
        self.assertNotEqual(second.returncode, 0)
        self.assertIn(str(self.server.data_dir), second.stderr)


class LiteServerStopTests(SimpleTestCase):
    def test_closing_standard_input_stops_the_server(self):
        """How the desktop app stops it: Windows has no SIGTERM."""
        with tempfile.TemporaryDirectory() as data_dir:
            server = LiteServer(Path(data_dir))
            server.start("--stop-with-stdin")
            self.addCleanup(server.kill)
            server.close_stdin()
            exit_code = server.process.wait(SHUTDOWN_TIMEOUT_SECONDS)
            self.assertEqual(exit_code, 0, server.log())

    @unittest.skipIf(sys.platform == "win32", "Windows has no SIGTERM")
    def test_server_shuts_down_cleanly_on_sigterm(self):
        with tempfile.TemporaryDirectory() as data_dir:
            server = LiteServer(Path(data_dir))
            server.start()
            self.assertEqual(server.stop(), 0, server.log())

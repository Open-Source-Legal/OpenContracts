"""End to end: one ``run_lite`` process, no PostgreSQL, Redis or sidecars.

Starts the real server on an empty data directory and drives it over HTTP and
a WebSocket the way the frontend does: log in, upload a PDF, wait for the
in-process worker to parse and embed it, search it, and receive the
"document processed" push.
"""

import asyncio
import base64
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import IO, Any

from django.conf import settings
from django.test import SimpleTestCase

from config.websocket.middleware import WS_AUTH_SUBPROTOCOL
from opencontractserver.tests.lite import requires_sqlite

pytestmark = requires_sqlite

REPO_ROOT = Path(settings.ROOT_DIR)
SAMPLE_PDF = Path(__file__).parent.parent / "fixtures" / "sample.pdf"
TEST_EMBEDDER = "opencontractserver.pipeline.embedders.test_embedder.TestEmbedder"
USERNAME, PASSWORD = "admin", "smoke-test-pass"

_STARTUP_TIMEOUT_SECONDS = 180
_PROCESSING_TIMEOUT_SECONDS = 180
_REQUEST_TIMEOUT_SECONDS = 60
_SHUTDOWN_TIMEOUT_SECONDS = 30
# Beat sends its due tasks at startup and every 30 seconds after.
_BEAT_TIMEOUT_SECONDS = 90


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class LiteServerSmokeTests(SimpleTestCase):
    _tmp: tempfile.TemporaryDirectory
    _log: IO[str]
    port: int
    base_url: str
    log_path: Path
    server: subprocess.Popen
    token: str | None = None

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        try:
            import warp_ingest.ingestor.pdf_ingestor  # noqa: F401
        except Exception as exc:
            raise unittest.SkipTest(f"warp-ingest unavailable: {exc}") from exc

        cls._tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.port = _free_port()
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.log_path = Path(cls._tmp.name) / "server.log"
        environment = {
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "config.settings.lite",
            "OC_LITE_DATA_DIR": cls._tmp.name,
            "OC_LITE_FRONTEND_DIR": str(Path(cls._tmp.name) / "no-frontend"),
            "LITE_EMBEDDER": TEST_EMBEDDER,
            "TELEMETRY_ENABLED": "false",
            "DJANGO_SUPERUSER_USERNAME": USERNAME,
            "DJANGO_SUPERUSER_EMAIL": "admin@example.com",
            "DJANGO_SUPERUSER_PASSWORD": PASSWORD,
        }
        for inherited in ("DATABASE_URL", "OC_LITE_DATABASE", "LITE_TASK_MODE"):
            environment.pop(inherited, None)
        cls._log = cls.log_path.open("w")
        cls.addClassCleanup(cls._log.close)
        cls.server = subprocess.Popen(
            [sys.executable, "manage.py", "run_lite", "--port", str(cls.port)],
            cwd=REPO_ROOT,
            env=environment,
            stdout=cls._log,
            stderr=subprocess.STDOUT,
        )
        cls.addClassCleanup(cls._stop_server)
        cls._wait_until_healthy()
        cls.token = cls.graphql(
            "mutation($u:String!,$p:String!){tokenAuth(username:$u,password:$p){token}}",
            {"u": USERNAME, "p": PASSWORD},
        )["tokenAuth"]["token"]

    @classmethod
    def _stop_server(cls):
        if cls.server.poll() is None:
            cls.server.terminate()
            try:
                cls.server.wait(_SHUTDOWN_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                cls.server.kill()

    @classmethod
    def _server_log(cls) -> str:
        return cls.log_path.read_text()[-4000:]

    @classmethod
    def _wait_until_healthy(cls):
        deadline = time.monotonic() + _STARTUP_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            if cls.server.poll() is not None:
                raise AssertionError(f"run_lite exited early:\n{cls._server_log()}")
            try:
                with urllib.request.urlopen(f"{cls.base_url}/api/health/", timeout=2):
                    return
            except (urllib.error.URLError, OSError):
                time.sleep(0.5)
        raise AssertionError(f"run_lite never became healthy:\n{cls._server_log()}")

    @classmethod
    def graphql(cls, query: str, variables: dict | None = None) -> dict:
        headers = {"Content-Type": "application/json"}
        if cls.token:
            headers["Authorization"] = f"Bearer {cls.token}"
        request = urllib.request.Request(
            f"{cls.base_url}/graphql/",
            data=json.dumps({"query": query, "variables": variables or {}}).encode(),
            headers=headers,
        )
        with urllib.request.urlopen(
            request, timeout=_REQUEST_TIMEOUT_SECONDS
        ) as response:
            body = json.load(response)
        if body.get("errors"):
            raise AssertionError(
                f"GraphQL errors: {body['errors']}\n{cls._server_log()}"
            )
        return body["data"]

    def _upload(self, corpus_id: str | None, title: str) -> str:
        result = self.graphql(
            """mutation($file:String!,$corpus:ID,$title:String!){
                 uploadDocument(base64FileString:$file, filename:"sample.pdf",
                   title:$title, description:"smoke", makePublic:false,
                   addToCorpusId:$corpus){ok message document{id}}}""",
            {
                "file": base64.b64encode(SAMPLE_PDF.read_bytes()).decode(),
                "corpus": corpus_id,
                "title": title,
            },
        )["uploadDocument"]
        self.assertTrue(result["ok"], result["message"])
        return result["document"]["id"]

    def _wait_until_processed(self, document_id: str) -> dict:
        deadline = time.monotonic() + _PROCESSING_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            document = self.graphql(
                "query($id:ID!){document(id:$id){backendLock pageCount processingStatus}}",
                {"id": document_id},
            )["document"]
            if document["processingStatus"] == "FAILED":
                raise AssertionError(
                    f"processing failed: {document}\n{self._server_log()}"
                )
            if not document["backendLock"]:
                return document
            time.sleep(0.5)
        raise AssertionError(
            f"document never finished processing:\n{self._server_log()}"
        )

    def test_upload_is_parsed_embedded_and_searchable(self):
        corpus_id = self.graphql(
            'mutation{createCorpus(title:"Smoke", description:"smoke"){ok objId}}'
        )["createCorpus"]["objId"]
        document_id = self._upload(corpus_id, "Smoke document")
        document = self._wait_until_processed(document_id)
        self.assertEqual(document["processingStatus"], "COMPLETED")
        self.assertGreater(document["pageCount"], 0)

        annotations = self.graphql(
            """query($d:ID!,$c:ID!){annotations(documentId:$d, corpusId:$c,
                 structural:true, first:1){totalCount edges{node{rawText}}}}""",
            {"d": document_id, "c": corpus_id},
        )["annotations"]
        self.assertGreater(annotations["totalCount"], 0)
        phrase = annotations["edges"][0]["node"]["rawText"].split()[0]

        # Embeddings are written by follow-up tasks on the same worker.
        deadline = time.monotonic() + _PROCESSING_TIMEOUT_SECONDS
        hits: list = []
        while not hits and time.monotonic() < deadline:
            hits = self.graphql(
                """query($q:String!,$c:ID){semanticSearch(query:$q, corpusId:$c,
                     limit:3){similarityScore annotation{rawText}}}""",
                {"q": phrase, "c": corpus_id},
            )["semanticSearch"]
            if not hits:
                time.sleep(1)
        self.assertTrue(hits, f"semantic search found nothing\n{self._server_log()}")

        text_hits = self.graphql(
            "query($t:String!){discoverAnnotations(textSearch:$t, limit:3){rawText}}",
            {"t": phrase},
        )["discoverAnnotations"]
        self.assertTrue(text_hits)

    def test_worker_thread_pushes_notifications_over_the_websocket(self):
        try:
            import websockets
        except ImportError:
            self.skipTest("websockets client library not installed")

        async def scenario() -> list[str]:
            url = f"ws://127.0.0.1:{self.port}/ws/notification-updates/"
            received: list[str] = []
            subprotocols: Any = [WS_AUTH_SUBPROTOCOL, self.token]
            async with websockets.connect(url, subprotocols=subprotocols) as connection:
                await asyncio.to_thread(self._upload, None, "Pushed document")
                deadline = time.monotonic() + _PROCESSING_TIMEOUT_SECONDS
                while time.monotonic() < deadline:
                    frame = json.loads(
                        await asyncio.wait_for(
                            connection.recv(), _PROCESSING_TIMEOUT_SECONDS
                        )
                    )
                    received.append(frame.get("type"))
                    if frame.get("type") == "NOTIFICATION_CREATED":
                        break
            return received

        self.assertIn(
            "NOTIFICATION_CREATED", asyncio.run(scenario()), self._server_log()
        )

    def test_periodic_tasks_reach_the_worker(self):
        """Beat and the worker share one in-memory broker only if they share
        one process: a forked beat would schedule tasks nobody consumes."""
        scheduled = "process_pending_ingestion_operations"
        deadline = time.monotonic() + _BEAT_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            log = self.log_path.read_text()
            if re.search(rf"Task \S*{scheduled}\[[^\]]+\] succeeded", log):
                return
            time.sleep(1)
        self.fail(f"no periodic task ran:\n{self._server_log()}")

    def test_server_is_a_single_process(self):
        children = Path(f"/proc/{self.server.pid}/task/{self.server.pid}/children")
        if not children.exists():
            self.skipTest("needs Linux /proc")
        self.assertEqual(children.read_text().split(), [])

    def test_frontend_routes_and_runtime_config(self):
        with urllib.request.urlopen(f"{self.base_url}/env-config.js") as response:
            config = response.read().decode()
        self.assertIn(f'"REACT_APP_API_ROOT_URL": "{self.base_url}"', config)
        with urllib.request.urlopen(f"{self.base_url}/corpuses") as response:
            self.assertIn(b"no frontend build was found", response.read())

    def test_zz_server_shuts_down_cleanly_on_sigterm(self):
        """Named to run last: it stops the shared server."""
        self.server.terminate()
        self.assertIsNotNone(self.server.wait(_SHUTDOWN_TIMEOUT_SECONDS))

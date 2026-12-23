"""A real ``run_lite`` process to test against, driven over HTTP."""

from __future__ import annotations

import base64
import json
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from opencontractserver.tests.lite.test_bootstrap import REPO_ROOT, lite_environment

SAMPLE_PDF = Path(__file__).parent.parent / "fixtures" / "sample.pdf"
TEST_EMBEDDER = "opencontractserver.pipeline.embedders.test_embedder.TestEmbedder"
USERNAME, PASSWORD = "admin", "smoke-test-pass"

STARTUP_TIMEOUT_SECONDS = 180
PROCESSING_TIMEOUT_SECONDS = 180
SHUTDOWN_TIMEOUT_SECONDS = 60
_REQUEST_TIMEOUT_SECONDS = 60
_LOG_TAIL_CHARACTERS = 4000


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class LiteServer:
    """One server on ``data_dir``. It can be stopped and started again."""

    process: subprocess.Popen
    token: str | None = None

    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.log_path = data_dir / "server.log"
        self.port = free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"

    def start(self, *args: str) -> None:
        with self.log_path.open("a") as log:
            self.process = subprocess.Popen(
                [sys.executable, "manage.py", "run_lite", "--port", str(self.port)]
                + list(args),
                cwd=REPO_ROOT,
                env=lite_environment(
                    self.data_dir,
                    OC_LITE_FRONTEND_DIR=str(self.data_dir / "no-frontend"),
                    LITE_EMBEDDER=TEST_EMBEDDER,
                    DJANGO_SUPERUSER_USERNAME=USERNAME,
                    DJANGO_SUPERUSER_EMAIL="admin@example.com",
                    DJANGO_SUPERUSER_PASSWORD=PASSWORD,
                ),
                stdin=subprocess.PIPE,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        self.wait_for(self._is_healthy, STARTUP_TIMEOUT_SECONDS, "become healthy")
        self.token = None
        self.token = self.graphql(
            "mutation($u:String!,$p:String!){tokenAuth(username:$u,password:$p){token}}",
            {"u": USERNAME, "p": PASSWORD},
        )["tokenAuth"]["token"]

    def stop(self) -> int:
        """Ask the server to stop, and return its exit code."""
        self.process.terminate()
        try:
            return self.process.wait(SHUTDOWN_TIMEOUT_SECONDS)
        finally:
            self.kill()

    def kill(self) -> None:
        """End the process as a crash would. Harmless if it already ended."""
        self.process.kill()
        self.process.wait()
        self.close_stdin()

    def close_stdin(self) -> None:
        assert self.process.stdin is not None
        self.process.stdin.close()

    def log(self) -> str:
        return self.log_path.read_text()[-_LOG_TAIL_CHARACTERS:]

    def wait_for(self, condition: Callable[[], Any], seconds: float, what: str) -> Any:
        """Poll until ``condition()`` is truthy, and return what it returned."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise AssertionError(f"run_lite exited early:\n{self.log()}")
            if result := condition():
                return result
            time.sleep(0.5)
        raise AssertionError(f"run_lite did not {what} in time:\n{self.log()}")

    def _is_healthy(self) -> bool:
        try:
            with self.open("/api/health/"):
                return True
        except (urllib.error.URLError, OSError):
            return False

    def open(self, path: str):
        return urllib.request.urlopen(
            f"{self.base_url}{path}", timeout=_REQUEST_TIMEOUT_SECONDS
        )

    def graphql(self, query: str, variables: dict | None = None) -> dict:
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(
            f"{self.base_url}/graphql/",
            data=json.dumps({"query": query, "variables": variables or {}}).encode(),
            headers=headers,
        )
        with urllib.request.urlopen(
            request, timeout=_REQUEST_TIMEOUT_SECONDS
        ) as response:
            body = json.load(response)
        if body.get("errors"):
            raise AssertionError(f"GraphQL errors: {body['errors']}\n{self.log()}")
        return body["data"]

    def create_corpus(self) -> str:
        return self.graphql(
            'mutation{createCorpus(title:"Smoke", description:"smoke"){ok objId}}'
        )["createCorpus"]["objId"]

    def upload(
        self,
        corpus_id: str | None,
        title: str,
        content: bytes | None = None,
        filename: str = "sample.pdf",
    ) -> str:
        """Upload ``content`` (default: the sample PDF); return the document id."""
        result = self.graphql(
            """mutation($file:String!,$name:String!,$corpus:ID,$title:String!){
                 uploadDocument(base64FileString:$file, filename:$name,
                   title:$title, description:"smoke", makePublic:false,
                   addToCorpusId:$corpus){ok message document{id}}}""",
            {
                "file": base64.b64encode(content or SAMPLE_PDF.read_bytes()).decode(),
                "name": filename,
                "corpus": corpus_id,
                "title": title,
            },
        )["uploadDocument"]
        assert result["ok"], result["message"]
        return result["document"]["id"]

    def wait_until_processed(self, document_id: str) -> dict:
        def processed() -> dict | None:
            document = self.graphql(
                """query($id:ID!){document(id:$id){
                     backendLock pageCount processingStatus pdfFile txtExtractFile}}""",
                {"id": document_id},
            )["document"]
            if document["processingStatus"] == "FAILED":
                raise AssertionError(f"processing failed: {document}\n{self.log()}")
            return None if document["backendLock"] else document

        return self.wait_for(processed, PROCESSING_TIMEOUT_SECONDS, "process it")

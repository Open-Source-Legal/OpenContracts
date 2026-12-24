"""Work in progress survives the server being killed."""

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

from django.test import SimpleTestCase

from opencontractserver.constants.lite import LITE_DATABASE_FILENAME
from opencontractserver.tests.lite import requires_sqlite
from opencontractserver.tests.lite.server import (
    PROCESSING_TIMEOUT_SECONDS,
    SAMPLE_PDF,
    LiteServer,
)

pytestmark = requires_sqlite

_DOCUMENTS = 4


@unittest.skipIf(sys.platform == "win32", "Windows has no SIGKILL")
class LiteRestartTests(SimpleTestCase):
    def test_documents_interrupted_by_a_crash_are_finished_once(self):
        with tempfile.TemporaryDirectory() as data_dir:
            server = LiteServer(Path(data_dir))
            server.start()
            self.addCleanup(server.kill)
            corpus_id = server.create_corpus()

            def upload(number: int) -> str:
                # A trailing comment keeps the PDF valid and its hash unique. A
                # second file of the same name would be a new version of the first.
                content = SAMPLE_PDF.read_bytes() + b"\n%% copy %d\n" % number
                return server.upload(
                    corpus_id, f"Copy {number}", content, f"copy-{number}.pdf"
                )

            def annotations(document_id: str) -> int:
                return server.graphql(
                    """query($d:ID!,$c:ID!){annotations(documentId:$d,
                         corpusId:$c, structural:true){totalCount}}""",
                    {"d": document_id, "c": corpus_id},
                )["annotations"]["totalCount"]

            uninterrupted = upload(0)
            server.wait_until_processed(uninterrupted)
            expected = annotations(uninterrupted)
            self.assertGreater(expected, 0)

            interrupted = [upload(n + 1) for n in range(_DOCUMENTS)]
            server.kill()
            self.assertGreater(
                self._scalar(
                    server, "SELECT COUNT(*) FROM documents_document WHERE backend_lock"
                ),
                0,
                "nothing was interrupted, so this proves nothing",
            )

            server.start()
            for document_id in interrupted:
                document = server.wait_until_processed(document_id)
                self.assertEqual(document["processingStatus"], "COMPLETED")
                self.assertEqual(annotations(document_id), expected)
            server.wait_for(
                lambda: self._scalar(server, _WITHOUT_EMBEDDING) == 0,
                PROCESSING_TIMEOUT_SECONDS,
                "embed every annotation",
            )
            self.assertEqual(server.stop(), 0, server.log())

    @staticmethod
    def _scalar(server: LiteServer, sql: str) -> int:
        db = sqlite3.connect(server.data_dir / LITE_DATABASE_FILENAME, timeout=60)
        try:
            return db.execute(sql).fetchone()[0]
        finally:
            db.close()


_WITHOUT_EMBEDDING = """
    SELECT COUNT(*) FROM annotations_annotation a
    WHERE a.structural AND TRIM(a.raw_text) != '' AND NOT EXISTS (
        SELECT 1 FROM annotations_embedding e WHERE e.annotation_id = a.id)
"""

"""File types must not depend on what is installed on the computer."""

import mimetypes
import tempfile
from pathlib import Path

from django.test import RequestFactory, SimpleTestCase, override_settings

from opencontractserver.lite.file_types import use_standard_file_types
from opencontractserver.lite.views import frontend

_WORKER = "assets/pdf.worker.mjs"


class StandardFileTypesTests(SimpleTestCase):
    """On a computer that calls JavaScript plain text, as some Windows PCs do."""

    def setUp(self):
        self.addCleanup(use_standard_file_types)
        for extension in (".js", ".mjs"):
            mimetypes.add_type("text/plain", extension)
        mimetypes.add_type("application/x-legal", ".legal")

        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (folder / "assets").mkdir()
        (folder / "index.html").write_text("<html></html>")
        (folder / _WORKER).write_text("export {};")
        self.enterContext(override_settings(LITE_FRONTEND_DIR=folder))

    def _served_type(self, path: str) -> str:
        response = frontend(RequestFactory().get(f"/{path}"), path)
        self.addCleanup(response.file_to_stream.close)
        self.assertEqual(response.status_code, 200)
        return response["Content-Type"]

    def test_scripts_are_served_as_scripts(self):
        self.assertEqual(self._served_type(_WORKER), "text/plain")
        use_standard_file_types()
        self.assertEqual(self._served_type(_WORKER), "text/javascript")

    def test_types_only_the_computer_knows_are_kept(self):
        use_standard_file_types()
        self.assertEqual(mimetypes.guess_type("a.legal")[0], "application/x-legal")

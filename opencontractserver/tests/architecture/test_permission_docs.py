"""The permission docs point at code. Every pointer has to lead somewhere.

The guide once described classes that had been deleted long before. A pointer that
no longer resolves is the first sign of that, so it fails here.

Checked are relative links with their headings, and Python and TypeScript files in
backticks, with the symbol after ``::``. A symbol only has to occur in the file.
"""

import os
import re
from pathlib import Path
from typing import ClassVar

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[3]
DOCS = (
    *sorted((ROOT / "docs/permissioning").glob("*.md")),
    ROOT / "docs/architecture/query_permission_patterns.md",
    ROOT / "docs/architecture/sharing.md",
    ROOT / "docs/development/architecture_invariants.md",
)
CODE = ("config", "opencontractserver", "frontend/src", "frontend/tests", "scripts")

LINK = re.compile(r"\]\((?!https?:|mailto:)([^)\s#]*)(?:#([^)\s]*))?\)")
POINTER = re.compile(r"`([\w/.-]*\w\.(?:py|tsx?))(?:::([\w.]+)(?:\(\))?)?`")


def anchors(text):
    """The anchors GitHub gives to the headings of a document."""
    headings = re.findall(r"^#+ (.*)$", text, re.MULTILINE)
    return {re.sub(r"[^\w\- ]", "", h.lower()).replace(" ", "-") for h in headings}


def dangling(doc, text, files):
    """The links and code pointers of ``text`` that lead nowhere."""
    text = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
    for path, anchor in LINK.findall(text):
        target = Path(os.path.normpath(doc.parent / path)) if path else doc
        if not target.exists():
            yield path
        elif anchor and target.suffix == ".md":
            if anchor not in anchors(target.read_text(encoding="utf-8")):
                yield f"{path}#{anchor}"
    for path, symbol in POINTER.findall(text):
        found = [f for f in files if f.as_posix().endswith(f"/{path}")]
        name = re.compile(rf"\b{symbol.rpartition('.')[2]}\b")
        if not any(name.search(f.read_text(encoding="utf-8")) for f in found):
            yield f"{path}::{symbol}" if symbol else path


class PermissionDocsTests(SimpleTestCase):
    files: ClassVar[list[Path]]

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.files = [ROOT / "manage.py"] + [
            file
            for folder in CODE
            for pattern in ("*.py", "*.ts", "*.tsx")
            for file in (ROOT / folder).rglob(pattern)
            if "node_modules" not in file.parts
        ]

    def test_every_pointer_leads_somewhere(self):
        for doc in DOCS:
            with self.subTest(doc=doc.relative_to(ROOT).as_posix()):
                text = doc.read_text(encoding="utf-8")
                self.assertEqual(sorted(set(dangling(doc, text, self.files))), [])

    def test_a_dangling_pointer_is_found(self):
        doc = DOCS[0]
        text = (
            f"[gone](nowhere.md) [heading]({doc.name}#no-such-heading) `gone.py` "
            "`policies.py::Gone` `policies.py::POLICIE` `policies.py::POLICIES` "
            "`explain.py::explain_access()` [here](README.md)"
        )
        self.assertEqual(
            sorted(dangling(doc, text, self.files)),
            sorted(
                [
                    "nowhere.md",
                    f"{doc.name}#no-such-heading",
                    "gone.py",
                    "policies.py::Gone",
                    "policies.py::POLICIE",
                ]
            ),
        )

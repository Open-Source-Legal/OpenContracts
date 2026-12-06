"""Only the pipeline adapters import Doc Chipper — test enforcement.

The scanner and its scope live in
``opencontractserver/shared/doc_chipper_boundary_audit.py``; this module pins
its behaviour and runs it over the tree. ``SimpleTestCase`` classes, so both
``pytest`` (CI) and ``manage.py test`` collect them.
"""

from __future__ import annotations

from django.test import SimpleTestCase

from opencontractserver.shared.doc_chipper_boundary_audit import (
    ADAPTER_ROOT,
    ALLOWED_FILES,
    REPO_ROOT,
    audit_imports,
    format_violation,
    is_allowed,
    iter_importing_modules,
    scan_imports,
)


class ScannerTests(SimpleTestCase):
    def test_every_import_form_is_found(self) -> None:
        source = "\n".join(
            [
                "import doc_chipper",
                "import os, doc_chipper.core.document as documents",
                "from doc_chipper.core.exceptions import DocChipperError",
                "def late():",
                "    from doc_chipper import DocumentInput",
            ]
        )

        self.assertEqual(scan_imports(source), [1, 2, 3, 5])

    def test_lookalikes_are_not_imports_of_the_library(self) -> None:
        source = "\n".join(
            [
                "import doc_chipper_tools",
                "from opencontractserver.pipeline.base.doc_chipper import x",
                "from . import doc_chipper",
                "from .doc_chipper import DocChipperParser",
                "NAME = 'doc_chipper'  # import doc_chipper",
            ]
        )

        self.assertEqual(scan_imports(source), [])

    def test_only_the_pipeline_package_and_the_allow_list_are_inside(self) -> None:
        package = REPO_ROOT / "opencontractserver"

        self.assertTrue(is_allowed(package / "pipeline" / "parsers" / "new_parser.py"))
        self.assertTrue(is_allowed(REPO_ROOT / "scripts/remote_ingest/parsers.py"))
        self.assertFalse(is_allowed(package / "tasks" / "doc_tasks.py"))
        self.assertFalse(is_allowed(REPO_ROOT / "scripts/remote_ingest/enrichers.py"))

    def test_a_violation_names_the_line_and_the_way_out(self) -> None:
        message = format_violation(
            REPO_ROOT / "opencontractserver" / "tasks" / "doc_tasks.py", 12
        )

        self.assertIn("opencontractserver/tasks/doc_tasks.py:12", message)
        self.assertIn("opencontractserver/pipeline/", message)
        self.assertIn("ALLOWED_FILES", message)


class BoundaryTests(SimpleTestCase):
    def test_doc_chipper_is_imported_only_behind_the_pipeline_adapters(self) -> None:
        violations = audit_imports()

        self.assertEqual(
            violations,
            [],
            "\n" + "\n".join(format_violation(path, line) for path, line in violations),
        )

    def test_the_scan_sees_the_adapters(self) -> None:
        """Guards against a scan that passes because it found nothing."""
        importing = {path for path, _ in iter_importing_modules()}

        self.assertIn(ADAPTER_ROOT / "base" / "doc_chipper.py", importing)
        self.assertIn(ADAPTER_ROOT / "parsers" / "docling_parser_rest.py", importing)
        self.assertTrue(all(is_allowed(path) for path in importing))

    def test_every_allow_list_entry_is_still_needed(self) -> None:
        importing = {
            path.relative_to(REPO_ROOT).as_posix()
            for path, _ in iter_importing_modules()
        }

        for entry, reason in ALLOWED_FILES.items():
            with self.subTest(entry=entry):
                self.assertTrue(reason.strip(), "an allow-list entry needs a reason")
                self.assertIn(entry, importing)

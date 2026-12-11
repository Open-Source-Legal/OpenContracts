"""A split-out package is imported only at its seam — test enforcement.

The scanner and the boundaries live in
``opencontractserver/shared/package_boundary_audit.py``; this module pins the
scanner's behaviour and runs it over the tree. ``SimpleTestCase`` classes, so
both ``pytest`` (CI) and ``manage.py test`` collect them.
"""

from __future__ import annotations

from django.test import SimpleTestCase

from opencontractserver.shared.package_boundary_audit import (
    BOUNDARIES,
    CONTRACT_DATA_MODEL,
    DOC_CHIPPER,
    OC_EXTRACT,
    REPO_ROOT,
    audit_imports,
    format_violation,
    iter_importing_modules,
    scan_imports,
)

SERVER = REPO_ROOT / "opencontractserver"


def _importing(boundary) -> set[str]:
    return {
        path.relative_to(REPO_ROOT).as_posix()
        for path, _ in iter_importing_modules(boundary)
    }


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

        self.assertEqual(scan_imports(source, "doc_chipper"), [1, 2, 3, 5])

    def test_lookalikes_are_not_imports_of_the_package(self) -> None:
        source = "\n".join(
            [
                "import doc_chipper_tools",
                "from opencontractserver.pipeline.base.doc_chipper import x",
                "from . import doc_chipper",
                "from .doc_chipper import DocChipperParser",
                "NAME = 'doc_chipper'  # import doc_chipper",
            ]
        )

        self.assertEqual(scan_imports(source, "doc_chipper"), [])

    def test_only_the_named_package_is_matched(self) -> None:
        source = "from oc_extract.llm import is_anthropic_model\nimport doc_chipper"

        self.assertEqual(scan_imports(source, "oc_extract"), [1])
        self.assertEqual(scan_imports(source, "doc_chipper"), [2])

    def test_a_violation_names_the_line_the_package_and_the_way_out(self) -> None:
        message = format_violation(OC_EXTRACT, SERVER / "tasks" / "agent_tasks.py", 12)

        self.assertIn("opencontractserver/tasks/agent_tasks.py:12", message)
        self.assertIn("`oc_extract`", message)
        self.assertIn("standalone_extraction.md", message)
        self.assertIn("seam_files", message)


class BoundaryTests(SimpleTestCase):
    def test_each_package_is_imported_only_at_its_seam(self) -> None:
        for boundary in BOUNDARIES:
            with self.subTest(package=boundary.package):
                violations = audit_imports(boundary)

                self.assertEqual(
                    violations,
                    [],
                    "\n"
                    + "\n".join(
                        format_violation(boundary, path, line)
                        for path, line in violations
                    ),
                )

    def test_every_seam_file_is_still_needed_and_says_why(self) -> None:
        """A listed module that stopped importing the package must be removed."""
        for boundary in BOUNDARIES:
            importing = _importing(boundary)
            for entry, reason in boundary.seam_files.items():
                with self.subTest(package=boundary.package, entry=entry):
                    self.assertTrue(reason.strip(), "a seam file needs a reason")
                    self.assertIn(entry, importing)

    def test_the_scan_sees_each_package(self) -> None:
        """Guards against a scan that passes because it found nothing."""
        for boundary in BOUNDARIES:
            with self.subTest(package=boundary.package):
                self.assertTrue(_importing(boundary))


class DocChipperBoundaryTests(SimpleTestCase):
    def test_the_pipeline_package_and_the_listed_script_are_the_seam(self) -> None:
        self.assertTrue(
            DOC_CHIPPER.allows(SERVER / "pipeline" / "parsers" / "new_parser.py")
        )
        self.assertTrue(
            DOC_CHIPPER.allows(REPO_ROOT / "scripts/remote_ingest/parsers.py")
        )
        self.assertFalse(DOC_CHIPPER.allows(SERVER / "tasks" / "doc_tasks.py"))
        self.assertFalse(DOC_CHIPPER.allows(SERVER / "pipeline_tools" / "parser.py"))
        self.assertFalse(
            DOC_CHIPPER.allows(REPO_ROOT / "scripts/remote_ingest/enrichers.py")
        )

    def test_the_adapters_are_what_imports_it(self) -> None:
        importing = _importing(DOC_CHIPPER)

        self.assertIn("opencontractserver/pipeline/base/doc_chipper.py", importing)
        self.assertIn(
            "opencontractserver/pipeline/parsers/docling_parser_rest.py", importing
        )


class OcExtractBoundaryTests(SimpleTestCase):
    def test_the_seam_is_exactly_the_modules_that_import_it(self) -> None:
        """No directory is open to it, so the list is the whole dependency."""
        self.assertEqual(OC_EXTRACT.seam_dirs, ())
        self.assertEqual(_importing(OC_EXTRACT), set(OC_EXTRACT.seam_files))

    def test_callers_of_a_shared_helper_are_outside_the_seam(self) -> None:
        for consumer in (
            SERVER / "llms" / "agents" / "pydantic_ai_agents.py",
            SERVER / "tasks" / "agent_tasks.py",
            SERVER / "corpuses" / "services" / "branding.py",
            SERVER / "research" / "constants.py",
        ):
            with self.subTest(consumer=consumer.name):
                self.assertTrue(consumer.exists())
                self.assertFalse(OC_EXTRACT.allows(consumer))


class ContractDataModelBoundaryTests(SimpleTestCase):
    def test_the_two_type_modules_are_the_whole_seam(self) -> None:
        self.assertEqual(CONTRACT_DATA_MODEL.seam_dirs, ())
        self.assertEqual(
            _importing(CONTRACT_DATA_MODEL),
            {
                "opencontractserver/types/dicts.py",
                "opencontractserver/types/enums.py",
            },
        )

    def test_modules_that_use_the_types_are_outside_the_seam(self) -> None:
        for consumer in (
            SERVER / "utils" / "etl.py",
            SERVER / "pipeline" / "base" / "parser.py",
            SERVER / "types" / "protocols.py",
            REPO_ROOT / "config" / "graphql" / "schema.py",
        ):
            with self.subTest(consumer=consumer.name):
                self.assertTrue(consumer.exists())
                self.assertFalse(CONTRACT_DATA_MODEL.allows(consumer))

    def test_a_direct_import_is_reported_with_the_module_to_use(self) -> None:
        message = format_violation(CONTRACT_DATA_MODEL, SERVER / "utils" / "etl.py", 7)

        self.assertIn("opencontractserver/utils/etl.py:7", message)
        self.assertIn("`contract_data_model`", message)
        self.assertIn("opencontractserver.types.dicts", message)

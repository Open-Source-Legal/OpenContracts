"""First-party packages are pinned to one exact release — test enforcement.

The scanner and the package list live in
``opencontractserver/shared/first_party_pins_audit.py``; this module pins its
behaviour and runs it over the repository. ``SimpleTestCase`` classes, so both
``pytest`` (CI) and ``manage.py test`` collect them. The npm side of the same
rule is enforced by ``frontend/src/__tests__/firstPartyPins.test.ts``.
"""

from __future__ import annotations

import io
import runpy
import subprocess
import sys
from contextlib import redirect_stderr
from unittest.mock import patch

from django.test import SimpleTestCase

from opencontractserver.shared import first_party_pins_audit
from opencontractserver.shared.first_party_pins_audit import (
    FIRST_PARTY_PYTHON,
    REPO_ROOT,
    audit,
    hook_pins,
    requirement_specifiers,
    scan_hook,
    scan_requirements,
)

REQUIREMENTS = """\
pypdf>=7.2.0,<8  # https://github.com/py-pdf/pypdf
plasmapdf==0.2.1  # https://github.com/Jsv4/plasmapdf
# tabula-razer==9.9.9 is only a comment
tabula-razer==0.1.0b2
doc-chipper[pdf,thumbnails,text]==0.3.1
contract-data-model==0.1.0
"""
HOOK = """\
        additional_dependencies:
          - django-stubs==5.2.1
          - plasmapdf==0.2.1
          - tabula-razer==0.1.0b2
          - doc-chipper==0.3.1
          - contract-data-model==0.1.0
"""


class RequirementsTests(SimpleTestCase):
    def test_extras_comments_and_other_packages_are_read_correctly(self) -> None:
        self.assertEqual(
            requirement_specifiers(REQUIREMENTS),
            {
                "plasmapdf": "==0.2.1",
                "tabula-razer": "==0.1.0b2",
                "doc-chipper": "==0.3.1",
                "contract-data-model": "==0.1.0",
            },
        )
        self.assertEqual(scan_requirements(REQUIREMENTS), [])

    def test_anything_but_one_exact_release_is_a_violation(self) -> None:
        for specifier in (">=0.3.1", "~=0.3.1", "==0.3.*", ">=0.3,<0.4", ""):
            with self.subTest(specifier=specifier):
                text = REQUIREMENTS.replace(
                    "doc-chipper[pdf,thumbnails,text]==0.3.1",
                    f"doc-chipper[pdf,thumbnails,text]{specifier}",
                )
                (violation,) = scan_requirements(text)
                self.assertIn("doc-chipper", violation)
                self.assertIn("==", violation)

    def test_a_first_party_package_missing_from_the_file_is_a_violation(self) -> None:
        text = REQUIREMENTS.replace("plasmapdf==0.2.1", "someotherpdf==0.2.1")

        (violation,) = scan_requirements(text)

        self.assertIn("plasmapdf", violation)
        self.assertIn("not listed", violation)


class HookTests(SimpleTestCase):
    def test_the_type_check_hook_installs_the_pinned_releases(self) -> None:
        pins = requirement_specifiers(REQUIREMENTS)

        self.assertEqual(
            hook_pins(HOOK),
            {
                "plasmapdf": "==0.2.1",
                "tabula-razer": "==0.1.0b2",
                "doc-chipper": "==0.3.1",
                "contract-data-model": "==0.1.0",
            },
        )
        self.assertEqual(scan_hook(HOOK, pins), [])

    def test_a_hook_left_behind_by_a_bump_is_a_violation(self) -> None:
        pins = requirement_specifiers(REQUIREMENTS)
        stale = HOOK.replace("doc-chipper==0.3.1", "doc-chipper==0.3.0")

        (violation,) = scan_hook(stale, pins)

        self.assertIn("doc-chipper", violation)
        self.assertIn("==0.3.0", violation)
        self.assertIn("==0.3.1", violation)

    def test_a_package_the_hook_does_not_install_is_not_a_violation(self) -> None:
        pins = requirement_specifiers(REQUIREMENTS)
        without = HOOK.replace("          - plasmapdf==0.2.1\n", "")

        self.assertEqual(scan_hook(without, pins), [])


class RepositoryTests(SimpleTestCase):
    def test_the_repository_follows_the_rule(self) -> None:
        self.assertEqual(audit(), [], "\n" + "\n".join(audit()))

    def test_the_scan_sees_every_first_party_package(self) -> None:
        """Guards against a scan that passes because it matched nothing."""
        requirements = (REPO_ROOT / "requirements" / "base.txt").read_text()

        self.assertEqual(
            set(requirement_specifiers(requirements)), set(FIRST_PARTY_PYTHON)
        )

    def test_the_entry_point_reports_each_violation_and_fails(self) -> None:
        violations = ["requirements/base.txt: `plasmapdf>=0.2` is not an exact pin"]
        stderr = io.StringIO()

        with patch.object(first_party_pins_audit, "audit", return_value=violations):
            with redirect_stderr(stderr):
                exit_code = first_party_pins_audit.main()

        self.assertEqual(exit_code, 1)
        self.assertEqual(stderr.getvalue().splitlines(), violations)

    def test_the_entry_point_is_silent_when_the_repository_is_clean(self) -> None:
        stderr = io.StringIO()

        with redirect_stderr(stderr), self.assertRaises(SystemExit) as exited:
            runpy.run_module(first_party_pins_audit.__name__, run_name="__main__")

        self.assertEqual(exited.exception.code, 0)
        self.assertEqual(stderr.getvalue(), "")

    def test_the_pre_commit_entry_point_passes_without_django(self) -> None:
        """The hook runs under the system Python, before Django is set up."""
        result = subprocess.run(
            [sys.executable, "-m", "opencontractserver.shared.first_party_pins_audit"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            env={"PATH": "/usr/bin:/bin"},
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

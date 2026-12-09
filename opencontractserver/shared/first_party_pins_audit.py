"""First-party packages are pinned to one exact release.

OpenContracts depends on packages that were split out of it and are published
separately (``docs/development/dependency_pinning.md``). They are 0.x
releases, where a patch may break the contract this repository relies on, so
each is pinned with ``==`` and moves only in a reviewed diff. The type-check
hook installs its own copy of some of them; that copy must be the same
release, or the hook checks against an API the application does not run.

Single source of truth for the Python side. Enforced by
``opencontractserver/tests/architecture/test_first_party_pins.py`` and by the
``first-party-pins`` pre-commit hook, which runs this module as a script. It
imports only the standard library, so the hook needs neither Django nor the
project's dependencies. The npm side of the rule is
``frontend/src/__tests__/firstPartyPins.test.ts``.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

# Published from repositories this project owns. Add a package here when it
# is split out.
FIRST_PARTY_PYTHON: tuple[str, ...] = (
    "contract-data-model",
    "doc-chipper",
    "plasmapdf",
    "tabula-razer",
)

# This file lives at ``<repo-root>/opencontractserver/shared/``.
REPO_ROOT: Path = Path(__file__).resolve().parents[2]
REQUIREMENTS_FILE: Path = REPO_ROOT / "requirements" / "base.txt"
HOOK_FILE: Path = REPO_ROOT / ".pre-commit-config.yaml"

_NAMES = "|".join(re.escape(name) for name in FIRST_PARTY_PYTHON)
# ``name[extras]<specifier>``, up to a trailing comment.
_REQUIREMENT = re.compile(
    rf"^(?P<name>{_NAMES})(?:\[[^\]]*\])?(?P<specifier>[^#\n]*)", re.MULTILINE
)
# An ``additional_dependencies`` list item in the pre-commit configuration.
_HOOK_ITEM = re.compile(
    rf"^\s*-\s*(?P<name>{_NAMES})(?:\[[^\]]*\])?(?P<specifier>[^#\s]*)", re.MULTILINE
)
# ``==`` and one release, with no wildcard.
_EXACT = re.compile(r"^==[0-9A-Za-z][0-9A-Za-z.!+_-]*$")


def _specifiers(pattern: re.Pattern[str], text: str) -> dict[str, str]:
    return {
        match["name"]: match["specifier"].strip() for match in pattern.finditer(text)
    }


def requirement_specifiers(requirements: str) -> dict[str, str]:
    """The version specifier of each first-party package in a requirements file."""
    return _specifiers(_REQUIREMENT, requirements)


def hook_pins(hook_config: str) -> dict[str, str]:
    """The first-party packages the pre-commit hooks install, with specifiers."""
    return _specifiers(_HOOK_ITEM, hook_config)


def scan_requirements(requirements: str) -> list[str]:
    """One message per first-party package that is not pinned with ``==``."""
    specifiers = requirement_specifiers(requirements)
    violations = []
    for name in FIRST_PARTY_PYTHON:
        if name not in specifiers:
            violations.append(
                f"requirements/base.txt: `{name}` is not listed — pin it with "
                f"`{name}==<release>`, or remove it from FIRST_PARTY_PYTHON in "
                "opencontractserver/shared/first_party_pins_audit.py."
            )
        elif not _EXACT.match(specifiers[name]):
            violations.append(
                f"requirements/base.txt: `{name}{specifiers[name]}` is not an "
                f"exact pin — use `{name}==<release>` so the release changes "
                "only in a reviewed diff."
            )
    return violations


def scan_hook(hook_config: str, pins: dict[str, str]) -> list[str]:
    """One message per hook dependency that differs from its requirements pin."""
    return [
        f".pre-commit-config.yaml: the hook installs `{name}{specifier}` but "
        f"requirements/base.txt pins `{name}{pins[name]}` — change both together."
        for name, specifier in hook_pins(hook_config).items()
        if name in pins and specifier != pins[name]
    ]


def audit() -> list[str]:
    """Check the repository's requirements file and hook configuration."""
    requirements = REQUIREMENTS_FILE.read_text(encoding="utf-8")
    return scan_requirements(requirements) + scan_hook(
        HOOK_FILE.read_text(encoding="utf-8"), requirement_specifiers(requirements)
    )


def main() -> int:
    violations = audit()
    for violation in violations:
        print(violation, file=sys.stderr)
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main())

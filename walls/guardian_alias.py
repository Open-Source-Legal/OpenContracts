"""Let code that still says ``import guardian`` run on Walls.

Third-party packages written against django-guardian import it by name. Call
:func:`install` at the top of your settings module (before Django loads
apps) and those imports resolve to the matching ``walls`` modules::

    import walls.guardian_alias

    walls.guardian_alias.install()

This is a bridge for code you do not own. Your own code should import from
``walls`` directly. ``install`` refuses to run when the real django-guardian
is importable, because two different libraries would then answer to one name.
"""

from __future__ import annotations

import importlib
import importlib.abc
import importlib.machinery
import importlib.util
import sys
from types import ModuleType
from typing import Any

_SUBMODULES = (
    "admin",
    "backends",
    "checks",
    "compat",
    "conf",
    "conf.settings",
    "core",
    "ctypes",
    "decorators",
    "exceptions",
    "forms",
    "management",
    "managers",
    "mixins",
    "models",
    "shortcuts",
    "utils",
)


class _AliasFinder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, fullname: str, path: Any = None, target: Any = None) -> Any:
        if fullname == "guardian" or fullname.split(".", 1)[0] == "guardian":
            suffix = fullname[len("guardian") :]
            if fullname == "guardian" or suffix[1:] in _SUBMODULES:
                return importlib.machinery.ModuleSpec(fullname, self, is_package=True)
        return None

    def create_module(self, spec: Any) -> ModuleType:
        return importlib.import_module("walls" + spec.name[len("guardian") :])

    def exec_module(self, module: ModuleType) -> None:
        return None


_finder = _AliasFinder()


def install() -> None:
    """Route ``guardian`` and ``guardian.<module>`` imports to ``walls``."""
    if _finder in sys.meta_path:
        return
    if (
        "guardian" not in sys.modules
        and importlib.util.find_spec("guardian") is not None
    ):
        raise RuntimeError(
            "django-guardian is installed. Uninstall it before aliasing "
            "'guardian' to 'walls'."
        )
    sys.meta_path.insert(0, _finder)


def uninstall() -> None:
    if _finder in sys.meta_path:
        sys.meta_path.remove(_finder)
    for name in [
        n for n in sys.modules if n == "guardian" or n.startswith("guardian.")
    ]:
        del sys.modules[name]

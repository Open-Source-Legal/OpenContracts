"""OpenContracts and Doc Chipper describe a parsed document the same way.

Doc Chipper (``doc-chipper`` on PyPI, package ``doc_chipper``) is this
pipeline extracted into a standalone library, and every in-tree parser,
converter, thumbnailer and enricher now runs on it through an adapter
(``test_doc_chipper_adapters.py``, ``test_doc_chipper_components.py``).

The export types come from ``contract-data-model``, which
``opencontractserver/types/`` re-exports. Doc Chipper still declares its own
copy; this holds the two together until it takes them from that package.
"""

from __future__ import annotations

from django.test import SimpleTestCase
from typing_extensions import is_typeddict


class ExportTypeParityTests(SimpleTestCase):
    """Doc Chipper declares its own copy until it depends on the shared package."""

    def test_shared_export_types_have_the_same_keys(self) -> None:
        from doc_chipper.types import dicts as chipper_dicts

        from opencontractserver.types import dicts as in_tree_dicts

        shared = [
            name
            for name, value in vars(in_tree_dicts).items()
            if is_typeddict(value) and is_typeddict(getattr(chipper_dicts, name, None))
        ]
        self.assertIn("OpenContractDocExport", shared)
        for name in shared:
            in_tree, chipper = getattr(in_tree_dicts, name), getattr(
                chipper_dicts, name
            )
            with self.subTest(type=name):
                self.assertEqual(in_tree.__required_keys__, chipper.__required_keys__)
                # Doc Chipper may add optional keys, which importers ignore.
                self.assertLessEqual(
                    in_tree.__optional_keys__, chipper.__optional_keys__
                )

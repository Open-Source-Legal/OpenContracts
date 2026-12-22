"""How a name, key or URI that a caller supplies is matched to a stored object."""

import sys

from django.test import SimpleTestCase

from opencontractserver.pipeline.utils import get_component_by_name


class ComponentPathTests(SimpleTestCase):
    """Exports and corpuses name components by path."""

    def test_only_component_modules_are_imported(self):
        # Shipped with Python, and nothing here uses it.
        self.assertNotIn("antigravity", sys.modules)
        with self.assertRaisesRegex(ValueError, "not found"):
            get_component_by_name("antigravity.Processor")
        self.assertNotIn("antigravity", sys.modules)

    def test_components_are_found_by_path(self):
        path = "opencontractserver.pipeline.parsers.oc_text_parser.TxtParser"
        self.assertEqual(get_component_by_name(path).__name__, "TxtParser")

    def test_a_path_must_name_a_component(self):
        with self.assertRaisesRegex(ValueError, "not found"):
            get_component_by_name("opencontractserver.corpuses.models.Corpus")

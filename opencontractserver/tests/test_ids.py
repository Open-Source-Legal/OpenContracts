"""IDs that arrive from clients, as relay IDs or as bare primary keys."""

from django.test import SimpleTestCase

from opencontractserver.utils.ids import from_global_id, primary_key, to_global_id


class PrimaryKeyTests(SimpleTestCase):
    def test_a_bare_key_is_never_decoded(self):
        self.assertNotEqual(from_global_id("2504").id, "")
        for pk in (*range(1, 10_000), 25_042_504):
            self.assertEqual(primary_key(str(pk)), pk)

    def test_a_relay_id(self):
        self.assertEqual(primary_key(to_global_id("ConversationType", 2504)), 2504)

    def test_anything_else_is_nothing(self):
        slug = to_global_id("CorpusType", "acme")
        negative = to_global_id("CorpusType", -5)
        long = "9" * 5_000
        for value in ("", "acme", "²", "-5", long, slug, negative, "not base64!"):
            with self.subTest(value=value[:20]):
                self.assertIsNone(primary_key(value))

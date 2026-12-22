"""What each query returns to a viewer, down to the individual field."""

from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings

from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import PipelineSettings
from opencontractserver.tests.helpers import execute_as
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id

PARSER = "opencontractserver.pipeline.parsers.llamaparse_parser.LlamaParseParser"


class ReadSurfaceCase(TestCase):
    def setUp(self):
        cache.clear()
        self.owner = User.objects.create_user(username="owner", email="m@x.com")
        self.reader = User.objects.create_user(username="reader", email="a@x.com")
        self.corpus = Corpus.objects.create(
            title="Deals", creator=self.owner, is_public=True
        )
        self.corpus_id = to_global_id("CorpusType", self.corpus.pk)

    def upload(self, text="Rent is 10", path="/lease.txt"):
        return self.corpus.import_content(
            content=text.encode(),
            user=self.owner,
            path=path,
            filename="lease.txt",
            file_type="text/plain",
        )[0]


class PipelineSettingsTests(ReadSurfaceCase):
    KEY = "llx-example"

    def configured(self, key=KEY):
        return override_settings(
            PARSER_KWARGS={PARSER: {"api_key": key, "language": "en"}}
        )

    def shown(self):
        settings = execute_as(self.reader, "{ pipelineSettings { parserKwargs } }")
        return settings["pipelineSettings"]["parserKwargs"][PARSER]

    def sync(self, *args):
        call_command(
            "migrate_pipeline_settings", "--sync-preferences", *args, verbosity=0
        )
        return PipelineSettings.get_instance(use_cache=False)

    def test_seeded_key_reaches_the_parser_and_not_the_api(self):
        with self.configured():
            settings = self.sync()
        self.assertEqual(settings.parser_kwargs[PARSER]["api_key"], "")
        self.assertEqual(
            settings.get_parser_kwargs(PARSER),
            {"api_key": self.KEY, "language": "en"},
        )
        self.assertNotIn(self.KEY, str(self.shown()))
        self.assertEqual(self.shown()["language"], "en")

    def test_rows_from_earlier_releases_are_not_shown_and_get_moved(self):
        stale = {PARSER: {"api_key": self.KEY}}
        PipelineSettings.get_instance()
        PipelineSettings.objects.update(parser_kwargs=stale, encrypted_secrets=None)
        PipelineSettings.clear_cache()
        self.assertEqual(self.shown(), {"api_key": "***"})
        settings = self.sync("--init-only")
        self.assertEqual(settings.parser_kwargs, {PARSER: {"api_key": ""}})
        self.assertEqual(settings.get_parser_kwargs(PARSER)["api_key"], self.KEY)

    def test_a_partial_save_moves_the_key_too(self):
        settings = PipelineSettings.get_instance(use_cache=False)
        settings.parser_kwargs = {PARSER: {"api_key": self.KEY}}
        settings.save(update_fields=["parser_kwargs"])
        settings = PipelineSettings.get_instance(use_cache=False)
        self.assertEqual(settings.parser_kwargs, {PARSER: {"api_key": ""}})
        self.assertEqual(settings.get_parser_kwargs(PARSER)["api_key"], self.KEY)

    def test_only_an_explicit_sync_replaces_a_stored_key(self):
        with self.configured():
            self.sync()
        with self.configured("llx-rotated"):
            for args, expected in (
                (("--init-only",), self.KEY),
                ((), "llx-rotated"),
            ):
                self.assertEqual(
                    self.sync(*args).get_parser_kwargs(PARSER)["api_key"], expected
                )

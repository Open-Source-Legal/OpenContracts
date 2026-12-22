"""What each query returns to a viewer, down to the individual field."""

from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings

from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import Annotation, Note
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


class SortKeyTests(ReadSurfaceCase):
    def texts(self, query, order, field):
        data = execute_as(self.reader, query, order=order)
        (connection,) = data.values()
        return [edge["node"][field] for edge in connection["edges"]]

    def test_annotations_sort_by_offered_columns_only(self):
        document = self.upload()
        for page, (text, creator) in enumerate(
            (("first", self.owner), ("second", self.reader)), start=1
        ):
            Annotation.objects.create(
                document=document,
                corpus=self.corpus,
                creator=creator,
                raw_text=text,
                page=page,
            )
        query = """query ($order: String) {
            annotations(orderBy: $order) { edges { node { rawText } } }
        }"""
        self.assertEqual(self.texts(query, "page", "rawText"), ["first", "second"])
        self.assertEqual(self.texts(query, "-page", "rawText"), ["second", "first"])
        # Any other key gives the default order, whatever the related values are.
        for key in ("creator__email", "-creator__email", "no_such_column"):
            self.assertEqual(self.texts(query, key, "rawText"), ["second", "first"])

    def test_annotations_of_a_document_sort_by_modified_only(self):
        document = self.upload()
        for text in ("first", "second"):
            Annotation.objects.create(
                document=document,
                corpus=self.corpus,
                creator=self.owner,
                raw_text=text,
            )
        Annotation.objects.create(
            document=document,
            corpus=self.corpus,
            creator=self.owner,
            raw_text="draft",
            created_by_analysis=Analysis.objects.create(
                analyzer=Analyzer.objects.create(
                    description="A", creator=self.owner, task_name="t"
                ),
                analyzed_corpus=self.corpus,
                creator=self.owner,
            ),
        )

        def texts(order):
            data = execute_as(
                self.reader,
                """query ($id: ID!, $order: String) { document(id: $id) {
                    docAnnotations(orderBy: $order) { edges { node { rawText } } }
                } }""",
                id=to_global_id("DocumentType", document.pk),
                order=order,
            )
            edges = data["document"]["docAnnotations"]["edges"]
            return [edge["node"]["rawText"] for edge in edges]

        self.assertEqual(texts("modified"), ["first", "second"])
        self.assertEqual(texts("-modified"), ["second", "first"])
        with self.assertRaisesMessage(AssertionError, "invalid_choice"):
            texts("creator__email")

    def test_notes_sort_by_offered_columns_only(self):
        document = self.upload()
        for title, creator in (("A", self.owner), ("B", self.reader)):
            Note.objects.create(
                document=document,
                corpus=self.corpus,
                creator=creator,
                title=title,
                content="",
            )
        query = """query ($order: String) {
            notes(orderBy: $order) { edges { node { title } } }
        }"""
        self.assertEqual(self.texts(query, "title", "title"), ["A", "B"])
        for key in ("creator__email", "-creator__email"):
            self.assertEqual(self.texts(query, key, "title"), ["B", "A"])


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

    def test_only_a_forced_sync_replaces_a_stored_key(self):
        with self.configured():
            self.sync()
        with self.configured("llx-rotated"):
            for args, expected in (
                (("--init-only",), self.KEY),
                ((), self.KEY),
                (("--force",), "llx-rotated"),
            ):
                self.assertEqual(
                    self.sync(*args).get_parser_kwargs(PARSER)["api_key"], expected
                )

    def admin(self, query, **variables):
        self.owner.is_superuser = True
        self.owner.save()
        (result,) = execute_as(self.owner, query, **variables).values()
        self.assertTrue(result["ok"], result)
        return PipelineSettings.get_instance(use_cache=False)

    def update(self, **variables):
        return self.admin(
            """mutation($parserKwargs: GenericScalar, $componentSettings: GenericScalar) {
                 updatePipelineSettings(
                   parserKwargs: $parserKwargs, componentSettings: $componentSettings
                 ) { ok message }
               }""",
            **variables,
        )

    def test_settings_can_be_sent_back_as_they_were_shown(self):
        with self.configured():
            self.sync()
        settings = self.update(
            parserKwargs={PARSER: {**self.shown(), "language": "de"}}
        )
        self.assertEqual(
            settings.get_parser_kwargs(PARSER), {"api_key": self.KEY, "language": "de"}
        )

    def test_a_submitted_credential_replaces_the_stored_one(self):
        # A parser of the deployment's own, which declares no secret settings.
        parser = "acme.parsers.Parser"
        for key in ("first", "second"):
            settings = self.update(parserKwargs={parser: {"service_token": key}})
            self.assertEqual(settings.parser_kwargs[parser], {"service_token": ""})
            self.assertEqual(settings.get_parser_kwargs(parser), {"service_token": key})

    def test_component_credentials_are_masked_and_survive_an_edit(self):
        embedder = "acme.embedders.Embedder"
        configured = {"url": "http://old", "nodes": [{"access_token": self.KEY}]}
        PipelineSettings.get_instance()
        PipelineSettings.objects.update(component_settings={embedder: configured})
        PipelineSettings.clear_cache()
        query = "{ pipelineSettings { componentSettings } }"
        shown = execute_as(self.reader, query)["pipelineSettings"]["componentSettings"]
        self.assertNotIn(self.KEY, str(shown))

        shown[embedder]["url"] = "http://new"
        settings = self.update(componentSettings=shown)
        self.assertEqual(
            settings.component_settings, {embedder: {**configured, "url": "http://new"}}
        )

    def test_deleting_a_secret_deletes_a_key_that_was_never_moved(self):
        PipelineSettings.get_instance()
        PipelineSettings.objects.update(parser_kwargs={PARSER: {"api_key": self.KEY}})
        PipelineSettings.clear_cache()
        settings = self.admin(
            """mutation($path: String!) {
                 deleteComponentSecrets(componentPath: $path) { ok message }
               }""",
            path=PARSER,
        )
        self.assertEqual(settings.get_parser_kwargs(PARSER), {"api_key": ""})

    def test_secrets_of_another_secret_key_are_not_replaced(self):
        settings = PipelineSettings.get_instance(use_cache=False)
        settings.set_secrets({PARSER: {"api_key": self.KEY}, "tool:web": {"k": "v"}})
        settings.save()
        with self.configured("llx-other"), override_settings(SECRET_KEY="wrong"):
            settings = self.sync("--force")
            self.assertEqual(settings.get_parser_kwargs(PARSER)["api_key"], "llx-other")
        settings = PipelineSettings.get_instance(use_cache=False)
        self.assertEqual(
            settings.get_secrets(),
            {PARSER: {"api_key": self.KEY}, "tool:web": {"k": "v"}},
        )

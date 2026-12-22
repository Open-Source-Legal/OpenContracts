"""What each query returns to a viewer, down to the individual field."""

from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import Annotation, Note
from opencontractserver.badges.models import Badge, UserBadge
from opencontractserver.badges.services import BadgeService
from opencontractserver.constants.document_processing import (
    CAML_ARTICLE_TITLE,
    MARKDOWN_MIME_TYPE,
)
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    UserReputation,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import (
    CorpusService,
    DocumentLifecycleService,
)
from opencontractserver.documents.models import (
    Document,
    DocumentPath,
    PipelineSettings,
)
from opencontractserver.documents.versioning import import_document
from opencontractserver.tests.helpers import execute_as
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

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

    def upload(self, text="Rent is 10", path="/lease.txt", user=None):
        return self.corpus.import_content(
            content=text.encode(),
            user=user or self.owner,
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

    def test_messages_sort_by_offered_columns_only(self):
        thread = Conversation.objects.create(
            title="Rent", creator=self.owner, chat_with_corpus=self.corpus
        )
        for content, creator in (("first", self.reader), ("second", self.owner)):
            ChatMessage.objects.create(
                conversation=thread, creator=creator, content=content, msg_type="HUMAN"
            )
        for order, expected in (
            ("created_at", ["first", "second"]),
            ("-created_at", ["second", "first"]),
            ("creator__email", ["first", "second"]),
            ("-creator__email", ["first", "second"]),
        ):
            with self.subTest(order=order):
                rows = execute_as(
                    self.owner,
                    """query ($id: ID!, $order: String) {
                        chatMessages(conversationId: $id, orderBy: $order) { content }
                    }""",
                    id=to_global_id("ConversationType", thread.pk),
                    order=order,
                )["chatMessages"]
                self.assertEqual([row["content"] for row in rows], expected)


class TrashTests(ReadSurfaceCase):
    QUERY = """query ($id: ID!) {
        deletedDocumentsInCorpus(corpusId: $id) { document { title } }
    }"""

    def setUp(self):
        super().setUp()
        self.document = self.upload()
        self.corpus.remove_document(document=self.document, user=self.owner)
        self.path = DocumentPath.objects.get(document=self.document, is_current=True)

    def listed(self, user):
        return len(
            execute_as(user, self.QUERY, id=self.corpus_id)["deletedDocumentsInCorpus"]
        )

    def test_trash_lists_documents_the_viewer_can_read(self):
        self.assertEqual(self.listed(self.owner), 1)
        self.assertEqual(self.listed(self.reader), 0)
        self.assertEqual(self.listed(AnonymousUser()), 0)
        set_permissions_for_obj_to_user(self.reader, self.document, [P.READ])
        self.assertEqual(self.listed(self.reader), 1)

    def test_restore_follows_the_same_rule(self):
        set_permissions_for_obj_to_user(self.reader, self.corpus, [P.CRUD])
        restore = DocumentLifecycleService.restore_document
        self.assertFalse(restore(self.reader, self.path)[0])
        set_permissions_for_obj_to_user(self.reader, self.document, [P.READ])
        self.assertTrue(restore(User.objects.get(pk=self.reader.pk), self.path)[0])

    def test_emptying_deletes_only_what_is_listed(self):
        theirs = self.upload(path="/theirs.txt", user=self.reader)
        self.corpus.remove_document(document=theirs, user=self.owner)
        self.assertEqual(self.listed(self.owner), 1)
        for deleted, ok in ((1, True), (0, False)):
            result = execute_as(
                self.owner,
                """mutation ($id: String!) {
                    emptyTrash(corpusId: $id) { ok message deletedCount }
                }""",
                id=self.corpus_id,
            )["emptyTrash"]
            self.assertEqual((result["deletedCount"], result["ok"]), (deleted, ok))
            self.assertIn("1 document(s) stay in the trash", result["message"])
        self.assertFalse(Document.objects.filter(pk=self.document.pk).exists())
        self.assertEqual(self.listed(self.reader), 1)

    def test_emptying_names_the_first_failures_and_counts_the_rest(self):
        for number in range(4):
            document = self.upload(path=f"/{number}.txt")
            self.corpus.remove_document(document=document, user=self.owner)
        with patch(
            "opencontractserver.documents.versioning.permanently_delete_document",
            side_effect=[(True, "")] + [(False, "in use")] * 4,
        ):
            deleted, message = DocumentLifecycleService.empty_trash(
                self.owner, self.corpus
            )
        self.assertEqual(deleted, 1)
        self.assertIn("Deleted 1 documents with 4 errors", message)
        self.assertEqual(message.count("in use"), 3)
        self.assertTrue(message.endswith("(and 1 more)"), message)


class DescriptionHistoryTests(ReadSurfaceCase):
    def test_corpus_read_covers_the_current_description_only(self):
        private = Corpus.objects.create(title="Draft", creator=self.owner)
        for body in ("First draft", "Final text"):
            with self.captureOnCommitCallbacks(execute=True):
                CorpusService.update_description(self.owner, private, body)
        private.refresh_from_db()
        private.is_public = True
        private.save()
        query = """query ($id: ID!) {
            corpus(id: $id) { descriptionRevisions { version snapshot } }
        }"""
        for user, expected in (
            (self.owner, [(2, "Final text"), (1, "First draft")]),
            (self.reader, [(2, "Final text")]),
            (AnonymousUser(), [(2, "Final text")]),
        ):
            with self.subTest(user=user):
                corpus = execute_as(
                    user, query, id=to_global_id("CorpusType", private.pk)
                )["corpus"]
                self.assertEqual(
                    [
                        (row["version"], row["snapshot"])
                        for row in corpus["descriptionRevisions"]
                    ],
                    expected,
                )

    def test_corpus_creator_sees_versions_written_by_others(self):
        with self.captureOnCommitCallbacks(execute=True):
            import_document(
                corpus=self.corpus,
                path=CAML_ARTICLE_TITLE,
                content=b"Theirs",
                user=self.reader,
                file_type=MARKDOWN_MIME_TYPE,
                title=CAML_ARTICLE_TITLE,
            )
        with self.captureOnCommitCallbacks(execute=True):
            CorpusService.update_description(self.owner, self.corpus, "Mine")
        # A version from before the corpus was public.
        Document.objects.filter(creator=self.reader).update(is_public=False)
        rows = execute_as(
            self.owner,
            "query ($id: ID!) { corpus(id: $id) { descriptionRevisions { snapshot } } }",
            id=self.corpus_id,
        )["corpus"]["descriptionRevisions"]
        self.assertEqual([row["snapshot"] for row in rows], ["Mine", "Theirs"])


class ProfileFieldTests(ReadSurfaceCase):
    QUERY = """query ($id: ID!, $other: ID!) {
        corpus(id: $id) { creator {
            slug isSuperuser isStaff dateJoined cookieConsentAccepted
            cookieConsentDate dismissedGettingStarted
            profileHeadline profileAboutMarkdown profileLinksMarkdown
            reputationGlobal reputationForCorpus(corpusId: $id)
            unreadable: reputationForCorpus(corpusId: $other)
        } }
    }"""

    def setUp(self):
        super().setUp()
        self.other = Corpus.objects.create(title="Private", creator=self.owner)
        for corpus in (None, self.corpus, self.other):
            UserReputation.objects.create(
                user=self.owner, corpus=corpus, reputation_score=7, creator=self.owner
            )
        User.objects.filter(pk=self.owner.pk).update(
            profile_headline="Counsel",
            profile_about_markdown="bio",
            profile_links_markdown="links",
            is_staff=True,
            is_superuser=True,
            cookie_consent_accepted=True,
            cookie_consent_date=timezone.now(),
            dismissed_getting_started=True,
            is_profile_public=False,
        )
        self.owner.refresh_from_db()

    def creator(self, user):
        return execute_as(
            user,
            self.QUERY,
            id=self.corpus_id,
            other=to_global_id("CorpusType", self.other.pk),
        )["corpus"]["creator"]

    def test_naming_a_creator_does_not_open_a_private_profile(self):
        for user in (self.reader, AnonymousUser()):
            with self.subTest(user=user):
                self.assertEqual(
                    self.creator(user),
                    {
                        "slug": self.owner.slug,
                        "isSuperuser": False,
                        "isStaff": False,
                        "dateJoined": None,
                        "cookieConsentAccepted": False,
                        "cookieConsentDate": None,
                        "dismissedGettingStarted": False,
                        "profileHeadline": "",
                        "profileAboutMarkdown": "",
                        "profileLinksMarkdown": "",
                        "reputationGlobal": 0,
                        "reputationForCorpus": 0,
                        "unreadable": 0,
                    },
                )

    def test_public_profile_is_readable_but_account_details_are_not(self):
        User.objects.filter(pk=self.owner.pk).update(is_profile_public=True)
        shown = self.creator(self.reader)
        self.assertEqual(shown["profileHeadline"], "Counsel")
        self.assertIsNotNone(shown["dateJoined"])
        self.assertEqual(shown["reputationGlobal"], 7)
        self.assertEqual(shown["reputationForCorpus"], 7)
        self.assertEqual(shown["unreadable"], 0)
        self.assertFalse(shown["isSuperuser"] or shown["isStaff"])

    def test_owner_sees_everything(self):
        shown = self.creator(self.owner)
        self.assertEqual(shown["profileAboutMarkdown"], "bio")
        self.assertEqual(shown["reputationGlobal"], 7)
        self.assertEqual(shown["unreadable"], 7)
        self.assertIsNotNone(shown["cookieConsentDate"])
        self.assertTrue(shown["dismissedGettingStarted"])
        self.assertTrue(
            shown["isSuperuser"] and shown["isStaff"] and shown["cookieConsentAccepted"]
        )

    def test_leaderboards_list_visible_profiles(self):
        query = """query ($id: ID!) {
            globalLeaderboard { slug } corpusLeaderboard(corpusId: $id) { slug }
        }"""
        for user, count in ((self.reader, 0), (self.owner, 1)):
            boards = execute_as(user, query, id=self.corpus_id)
            self.assertEqual([len(board) for board in boards.values()], [count] * 2)


class BadgeStatisticsTests(ReadSurfaceCase):
    def test_statistics_cover_badges_the_viewer_can_see(self):
        private = Corpus.objects.create(title="Private", creator=self.owner)
        for name, corpus in (("Welcome", None), ("Private team", private)):
            badge = Badge.objects.create(
                name=name,
                description=name,
                icon="Star",
                badge_type="CORPUS" if corpus else "GLOBAL",
                corpus=corpus,
                creator=self.owner,
            )
            UserBadge.objects.create(user=self.owner, badge=badge, corpus=corpus)
        query = """{ communityStats {
            totalBadgesAwarded badgeDistribution { badge { name } }
        } leaderboard(metric: BADGES) { entries { score badgeCount } } }"""
        for user, names in (
            (self.owner, {"Welcome", "Private team"}),
            (self.reader, {"Welcome"}),
            (AnonymousUser(), {"Welcome"}),
        ):
            with self.subTest(user=user):
                data = execute_as(user, query)
                stats, (entry,) = data["communityStats"], data["leaderboard"]["entries"]
                self.assertEqual(entry, dict.fromkeys(entry, len(names)))
                self.assertEqual(stats["totalBadgesAwarded"], len(names))
                self.assertEqual(
                    {row["badge"]["name"] for row in stats["badgeDistribution"]}, names
                )

    def test_corpus_access_does_not_walk_the_corpus_tree(self):
        for user in (self.reader, AnonymousUser()):
            badges = BadgeService.get_visible_user_badges(user)
            self.assertNotIn("RECURSIVE", str(badges.query))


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

    def test_damaged_secrets_are_not_replaced(self):
        PipelineSettings.get_instance()
        PipelineSettings.objects.update(encrypted_secrets=b"cut off")
        PipelineSettings.clear_cache()
        with self.configured():
            settings = self.sync("--force")
        self.assertEqual(bytes(settings.encrypted_secrets), b"cut off")
        self.assertEqual(settings.get_secrets(), {})
        self.assertEqual(settings.get_parser_kwargs(PARSER)["api_key"], self.KEY)


class RequestCacheTests(ReadSurfaceCase):
    def test_profile_visibility_is_asked_once_per_user(self):
        for title in ("One", "Two", "Three"):
            Corpus.objects.create(title=title, creator=self.owner, is_public=True)
        from opencontractserver.users.services import UserService

        with patch.object(
            UserService, "get_visible_users", wraps=UserService.get_visible_users
        ) as visible:
            data = execute_as(
                self.reader,
                "{ corpuses { edges { node { creator { profileHeadline } } } } }",
            )
        self.assertGreaterEqual(len(data["corpuses"]["edges"]), 4)
        self.assertEqual(visible.call_count, 1)

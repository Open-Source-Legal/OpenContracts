"""A fork belongs to whoever made it, from its first save onwards."""

from unittest.mock import AsyncMock, patch

from django.contrib.auth.models import AnonymousUser
from django.test import TestCase, TransactionTestCase, override_settings

from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.annotations.models import LabelSet
from opencontractserver.constants.corpus_forking import FORK_TITLE_PREFIX
from opencontractserver.conversations.models import ChatMessage, Conversation
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import CorpusService
from opencontractserver.documents.models import Document
from opencontractserver.tasks.export_tasks_v2 import build_corpus_v2_zip
from opencontractserver.tasks.fork_tasks import fork_corpus
from opencontractserver.tests.helpers import execute_as
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id

FORK = """
    mutation ($id: String!) {
        forkCorpus(corpusId: $id) { ok message newCorpus { id title isPublic } }
    }
"""


class ForkLifecycleTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="owner")
        self.reader = User.objects.create_user(username="reader")
        self.source = Corpus.objects.create(
            title="Precedents",
            creator=self.owner,
            is_public=True,
            corpus_agent_instructions="Be brief",
            upvote_count=4,
            score=4,
        )

    def fork(self):
        """Fork through the API and keep the task it queues."""
        with patch("config.graphql.corpus_mutations.fork_corpus.si") as queued:
            with self.captureOnCommitCallbacks(execute=True):
                data = execute_as(
                    self.reader,
                    FORK,
                    id=to_global_id("CorpusType", self.source.pk),
                )["forkCorpus"]
        self.assertTrue(data["ok"], data["message"])
        self.queued = queued.call_args
        return Corpus.objects.get(pk=self.queued.args[0]), data["newCorpus"]

    def fill(self):
        """Run the task that ``fork`` queued."""
        return fork_corpus.apply(args=self.queued.args, kwargs=self.queued.kwargs).get()

    def test_fork_starts_private_and_locked(self):
        fork, returned = self.fork()
        self.assertFalse(returned["isPublic"])
        self.assertTrue(fork.backend_lock)
        self.assertEqual(fork.creator, self.reader)
        self.assertEqual(fork.title, f"{FORK_TITLE_PREFIX}Precedents")
        self.assertEqual(fork.corpus_agent_instructions, "Be brief")
        self.assertEqual((fork.upvote_count, fork.score), (0, 0))
        self.assertNotEqual(fork.slug, self.source.slug)
        for user in (self.owner, AnonymousUser()):
            self.assertFalse(fork.user_can(user, P.READ))

    def test_fork_stays_private_once_filled(self):
        self.source.add_document(
            document=Document.objects.create(
                title="Lease", creator=self.owner, pdf_file_hash="a" * 64
            ),
            user=self.owner,
        )
        fork, _ = self.fork()
        self.assertEqual(self.fill(), fork.pk)
        fork.refresh_from_db()
        self.assertFalse(fork.is_public)
        self.assertFalse(fork.backend_lock)
        copies = fork._get_active_documents()
        self.assertEqual(copies.count(), 1)
        self.assertFalse(copies.filter(is_public=True).exists())

    def test_fork_outlives_its_source(self):
        fork, _ = self.fork()
        document = fork.add_document(
            document=Document.objects.create(title="Mine", creator=self.reader),
            user=self.reader,
        )[0]
        self.assertTrue(CorpusService.delete_corpus(self.owner, self.source).ok)
        fork.refresh_from_db()
        self.assertIsNone(fork.parent_id)
        self.assertTrue(Document.objects.filter(pk=document.pk).exists())

    def test_fork_outlives_a_source_deleted_during_the_copy(self):
        self.source.add_document(
            document=Document.objects.create(
                title="Lease", creator=self.owner, pdf_file_hash="a" * 64
            ),
            user=self.owner,
        )
        fork, _ = self.fork()

        def export_then_delete(**kwargs):
            archive = build_corpus_v2_zip(**kwargs)
            self.assertTrue(CorpusService.delete_corpus(self.owner, self.source).ok)
            return archive

        with patch(
            "opencontractserver.tasks.fork_tasks.build_corpus_v2_zip",
            export_then_delete,
        ):
            self.fill()
        fork.refresh_from_db()
        self.assertEqual((fork.parent_id, fork.error), (None, False))
        self.assertEqual(fork._get_active_documents().count(), 1)

    def test_copied_conversations_open_with_the_fork(self):
        document = self.source.add_document(
            document=Document.objects.create(
                title="Lease", creator=self.owner, pdf_file_hash="a" * 64
            ),
            user=self.owner,
        )[0]
        for title, kind, place in (
            ("On the corpus", "thread", {"chat_with_corpus": self.source}),
            ("On the lease", "thread", {"chat_with_document": document}),
            ("A chat", "chat", {"chat_with_corpus": self.source}),
        ):
            original = Conversation.objects.create(
                title=title,
                conversation_type=kind,
                creator=self.owner,
                is_public=True,
                **place,
            )
            ChatMessage.objects.create(
                conversation=original,
                creator=self.owner,
                msg_type="HUMAN",
                content="The rent is 10",
            )
        fork, _ = self.fork()
        self.assertEqual(self.fill(), fork.pk)

        stranger = User.objects.create_user(username="stranger")

        def titles(user, creator):
            rows = Conversation.objects.visible_to_user(user).filter(creator=creator)
            return sorted(rows.values_list("title", flat=True))

        everything = ["A chat", "On the corpus", "On the lease"]
        self.assertEqual(titles(self.reader, self.reader), everything)
        for user in (AnonymousUser(), self.owner, stranger):
            with self.subTest(user=str(user)):
                self.assertEqual(titles(user, self.reader), [])
                messages = ChatMessage.objects.visible_to_user(user)
                self.assertFalse(messages.filter(creator=self.reader).exists())
        # The originals keep their flag.
        self.assertEqual(titles(stranger, self.owner), everything)

        with self.captureOnCommitCallbacks(execute=True):
            fork.refresh_from_db()
            published = CorpusService.set_visibility(self.reader, fork, True)
        self.assertTrue(published.ok, published.error)
        self.assertEqual(titles(stranger, self.reader), everything[1:])

    def test_label_set_of_the_source_is_never_shared(self):
        self.source.label_set = LabelSet.objects.create(
            title="Ours", creator=self.owner
        )
        self.source.save()
        fork, _ = self.fork()
        self.assertIsNone(fork.label_set)
        self.fill()
        fork.refresh_from_db()
        self.assertEqual(fork.label_set.creator, self.reader)

    def test_rows_scoped_to_the_source_stay_behind(self):
        for scope, corpus in (("CORPUS", self.source), ("GLOBAL", None)):
            with self.subTest(scope=scope):
                agent = AgentConfiguration.objects.create(
                    name=f"Agent {scope}",
                    system_instructions="Help",
                    scope=scope,
                    corpus=corpus,
                    creator=self.owner,
                )
                self.source.default_agent = agent
                self.source.memory_document = Document.objects.create(
                    title="Memory", creator=self.owner
                )
                self.source.save()
                fork, _ = self.fork()
                self.assertIsNone(fork.memory_document_id)
                self.assertEqual(
                    fork.default_agent, agent if scope == "GLOBAL" else None
                )


class ForkBrandingTests(TransactionTestCase):
    @override_settings(
        CORPUS_AUTO_BRANDING_ENABLED=True, CORPUS_LOGO_GENERATION_ENABLED=False
    )
    def test_fork_keeps_the_readme_of_its_source(self):
        """Branding would write a second README to the path the task copies to."""
        owner, reader = (
            User.objects.create_user(username=name) for name in ("owner", "reader")
        )
        source = Corpus(title="Precedents", creator=owner, is_public=True)
        source._skip_signals = True
        source.save()
        CorpusService.update_description(owner, source, "# Read this first")
        with patch(
            "opencontractserver.llms.api.agents.for_corpus",
            new=AsyncMock(side_effect=RuntimeError("no LLM configured")),
        ) as agent:
            execute_as(reader, FORK, id=to_global_id("CorpusType", source.pk))
        agent.assert_not_called()
        fork = Corpus.objects.get(parent=source)
        self.assertEqual((fork.error, fork.backend_lock), (False, False))
        self.assertEqual(fork.description, "Read this first")

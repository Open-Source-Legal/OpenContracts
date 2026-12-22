"""A fork belongs to whoever made it, from its first save onwards."""

from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser
from django.test import TestCase

from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.constants.corpus_forking import FORK_TITLE_PREFIX
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import CorpusService
from opencontractserver.documents.models import Document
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
        """Fork through the API, then run the task it queues."""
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
        self.assertEqual(
            fork_corpus.apply(args=self.queued.args, kwargs=self.queued.kwargs).get(),
            fork.pk,
        )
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

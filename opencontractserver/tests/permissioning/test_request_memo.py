"""A request remembers what access checks found, until rights change."""

from types import SimpleNamespace

from django.contrib.auth.models import Group
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from config.graphql.document_queries import _resolve_Query_document
from config.graphql.document_types import _current_path_for_corpus
from opencontractserver.conversations.models import Conversation
from opencontractserver.corpuses.models import Corpus, CorpusFolder
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.shared.request_memo import (
    answering,
    forget_memos,
    request_memo,
)
from opencontractserver.tests.helpers import execute_as
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.users.services import UserService
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import (
    copy_grants,
    set_permissions_for_obj_to_user,
)


class RequestMemoTests(TestCase):
    owner: User
    colleague: User
    corpus: Corpus
    document: Document
    chat: Conversation

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username="owner")
        cls.colleague = User.objects.create_user(username="colleague")
        cls.corpus = Corpus.objects.create(title="Deals", creator=cls.owner)
        document = Document.objects.create(title="NDA", creator=cls.owner)
        cls.document, _, _ = cls.corpus.add_document(document, user=cls.owner)
        cls.chat = Conversation.objects.create(title="Chat", creator=cls.owner)

    def setUp(self):
        self.request = SimpleNamespace(user=self.colleague)

    def reads_chat(self, user=None):
        """What code that remembers an answer for the request does."""
        user = user or self.colleague
        answers = request_memo(self.request, "who reads the chat")
        if user.pk not in answers:
            answers[user.pk] = Conversation.objects.user_can(user, self.chat, P.READ)
        return answers[user.pk]

    def test_one_query_for_a_request(self):
        for ask in (
            self.reads_chat,
            lambda: UserService.check_user_visibility(
                self.colleague, self.owner.pk, request=self.request
            ),
        ):
            first = ask()
            with self.assertNumQueries(0):
                self.assertEqual(ask(), first)

    def test_checks_find_the_request_being_answered(self):
        """Nobody has to hand the request on, and a change of rights still counts."""

        def may_edit():
            corpus = Corpus.objects.get(pk=self.corpus.pk)  # Remembers nothing itself.
            with CaptureQueriesContext(connection) as asked:
                allowed = corpus.user_can(self.colleague, P.UPDATE)
            return allowed, len(asked)

        set_permissions_for_obj_to_user(self.colleague, self.corpus, [P.CRUD])
        alone = may_edit()
        self.assertTrue(alone[0])
        self.assertGreater(alone[1], 0)
        self.assertEqual(may_edit(), alone)
        with answering(self.request):
            self.assertEqual(may_edit(), alone)
            self.assertEqual(may_edit(), (True, 0))
            set_permissions_for_obj_to_user(self.colleague, self.corpus, [P.READ])
            self.assertFalse(may_edit()[0])

    def test_a_grant_counts_from_then_on(self):
        with answering(self.request):
            self.assertFalse(self.reads_chat())
            set_permissions_for_obj_to_user(self.colleague, self.chat, [P.READ])
            self.assertTrue(self.reads_chat())
            set_permissions_for_obj_to_user(self.colleague, self.chat, [])
            self.assertFalse(self.reads_chat())

    def test_a_copied_grant_counts_from_then_on(self):
        shared = Conversation.objects.create(title="Shared", creator=self.owner)
        set_permissions_for_obj_to_user(self.colleague, shared, [P.READ])
        with answering(self.request):
            self.assertFalse(self.reads_chat())
            copy_grants(shared, self.chat)
            self.assertTrue(self.reads_chat())

    def test_a_request_that_is_handed_over_forgets_too(self):
        """Not every caller runs inside ``answering``."""
        self.assertFalse(self.reads_chat())
        set_permissions_for_obj_to_user(
            self.colleague, self.chat, [P.READ], request=self.request
        )
        self.assertTrue(self.reads_chat())

    def test_joining_a_group_counts_from_then_on(self):
        lawyers = Group.objects.create(name="lawyers")
        with answering(self.request):
            request_memo(self.request, "test")["answer"] = "old"
            self.colleague.groups.add(lawyers)
            self.assertEqual(request_memo(self.request, "test"), {})

    def test_other_requests_keep_what_they_know(self):
        other = SimpleNamespace(user=self.owner)
        request_memo(other, "test")["answer"] = "kept"
        with answering(self.request):
            forget_memos()
        self.assertEqual(request_memo(other, "test"), {"answer": "kept"})
        forget_memos()  # Nobody is being answered.
        forget_memos(object())  # Never remembered anything.

    def test_people_do_not_share_answers(self):
        """A test client or a batch may act for several people with one request."""
        info = SimpleNamespace(context=self.request)
        document_id = to_global_id("DocumentType", self.document.pk)
        asks = {
            "chat": lambda user: self.reads_chat(user) or None,
            "document": lambda user: _resolve_Query_document(
                None, info, id=document_id
            ),
            "path": lambda user: _current_path_for_corpus(
                self.document, info, self.corpus.pk
            ),
        }
        for name, ask in asks.items():
            for user in (self.owner, self.colleague) * 2:
                with self.subTest(name, user=user.username):
                    self.request.user = user
                    answer = ask(user)
                    if user == self.owner:
                        self.assertIsNotNone(answer)
                    else:
                        self.assertIsNone(answer)

    def test_each_payload_shows_what_its_mutation_did(self):
        """Two moves in one request. The time of a move is remembered per request."""
        folder = CorpusFolder.objects.create(
            name="Signed", corpus=self.corpus, creator=self.owner
        )
        corpus, document, target = (
            to_global_id(name, row.pk)
            for name, row in (
                ("CorpusType", self.corpus),
                ("DocumentType", self.document),
                ("CorpusFolderType", folder),
            )
        )
        move = """
            moveDocumentToFolder(corpusId: $corpus, documentId: $document%s) {
                message document { lastModified(corpusId: $corpus) }
            }"""
        moves = f"there: {move % ', folderId: $folder'} back: {move % ''}"
        data = execute_as(
            self.owner,
            f"mutation ($corpus: ID!, $document: ID!, $folder: ID) {{ {moves} }}",
            corpus=corpus,
            document=document,
            folder=target,
        )
        shown = [data[name]["document"]["lastModified"] for name in ("there", "back")]
        moved = DocumentPath.objects.filter(document=self.document).order_by("pk")
        self.assertEqual(
            shown, [path.created.isoformat() for path in list(moved)[-2:]], data
        )

"""An agent that starts a run, moderates or posts does so by the rules of the mutations.

Both go through the same service methods, with the same rights and the same locks.
"""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest import skipUnless
from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from walls import barriers

from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.analyzer.services import AnalysisLifecycleService
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
    ModerationAction,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.extracts.models import Column, Extract, Fieldset
from opencontractserver.extracts.services import ExtractService
from opencontractserver.llms.agents.agent_factory import _usable_tools
from opencontractserver.llms.tools.core_tools.extracts_and_analyzers import (
    start_analysis,
    start_extract,
)
from opencontractserver.llms.tools.moderation_tools import (
    add_thread_message,
    delete_message,
    lock_thread,
)
from opencontractserver.llms.tools.pydantic_ai_tools import (
    PydanticAIDependencies,
    PydanticAIToolWrapper,
)
from opencontractserver.llms.tools.tool_factory import build_inject_params_for_context
from opencontractserver.llms.tools.tool_registry import ToolFunctionRegistry
from opencontractserver.tasks.extract_orchestrator_tasks import (
    mark_extract_complete,
    run_extract,
)
from opencontractserver.tests.helpers import execute_as, wait_for_a_blocked_query
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)

User = get_user_model()
enforced = override_settings(WALLS_ENFORCE_WALLS=True)
RUN = "opencontractserver.tasks.extract_orchestrator_tasks.run_extract"
ANALYZE = "opencontractserver.tasks.corpus_tasks.run_task_name_analyzer"


def gid(row) -> str:
    return to_global_id(f"{type(row).__name__}Type", row.pk)


class RunData:
    owner: ClassVar[Any]
    colleague: ClassVar[Any]
    admin: ClassVar[Any]
    corpus: ClassVar[Corpus]
    documents: ClassVar[list[Document]]
    schema: ClassVar[Fieldset]
    analyzer: ClassVar[Analyzer]

    @classmethod
    def fill(cls):
        cls.owner = User.objects.create_user("run-owner")
        cls.colleague = User.objects.create_user("run-colleague")
        cls.admin = User.objects.create_superuser("run-admin", password="x")
        by = {"creator": cls.owner}
        cls.corpus = Corpus.objects.create(title="Matter", **by)
        cls.documents = [
            cls.corpus.add_document(
                document=Document.objects.create(title=title, **by), user=cls.owner
            )[0]
            for title in ("Lease", "Annex")
        ]
        cls.schema = Fieldset.objects.create(name="Terms", is_public=True, **by)
        Column.objects.create(
            name="Rent", fieldset=cls.schema, output_type="str", query="Rent?", **by
        )
        cls.analyzer = Analyzer.objects.create(
            id="run.analyzer", task_name="run.analyzer", is_public=True, **by
        )
        for person in (cls.colleague, cls.admin):
            grant(person, cls.corpus, [P.READ])


class RunCase(RunData, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.fill()


class StartingAnExtractTests(RunCase):
    """It writes results into the corpus, so it takes UPDATE there on every way."""

    def setUp(self):
        for document in self.documents:
            grant(self.colleague, document, [P.READ])
        self.own = Extract.objects.create(
            name="Own", corpus=self.corpus, fieldset=self.schema, creator=self.colleague
        )

    def ways(self):
        corpus, schema = gid(self.corpus), gid(self.schema)
        mutations = {
            "createExtract": f'(corpusId: "{corpus}", fieldsetId: "{schema}", name: "E")',
            "startExtract": f'(extractId: "{gid(self.own)}")',
            "startExtractForDoc": f'(corpusId: "{corpus}", fieldsetId: "{schema}", '
            f'documentId: "{gid(self.documents[0])}")',
            "createExtractIteration": f'(sourceExtractId: "{gid(self.own)}", '
            'axis: "MODEL", autoStart: true)',
        }
        for name, arguments in mutations.items():
            query = f"mutation {{ {name}{arguments} {{ ok }} }}"
            yield name, lambda q=query, n=name: execute_as(self.colleague, q)[n]["ok"]

        def by_agent():
            try:
                start_extract(
                    corpus_id=self.corpus.pk,
                    fieldset_id=self.schema.pk,
                    user_id=self.colleague.pk,
                )
            except PermissionError:
                return False
            return True

        yield "start_extract", by_agent

    def test_a_reader_starts_none(self):
        before = Extract.objects.count()
        with patch(RUN) as run:
            for name, start in self.ways():
                with self.subTest(name), self.captureOnCommitCallbacks(execute=True):
                    self.assertFalse(start())
        run.s.assert_not_called()
        self.assertEqual(Extract.objects.count(), before)

    def test_an_editor_starts_one_on_every_way(self):
        grant(self.colleague, self.corpus, [P.READ, P.UPDATE])
        for name, start in self.ways():
            with (
                self.subTest(name),
                patch(RUN) as run,
                self.captureOnCommitCallbacks(execute=True),
            ):
                self.assertTrue(start())
            self.assertEqual(run.s.called, name != "createExtract", name)

    def test_a_document_of_ones_own_takes_no_corpus(self):
        document = Document.objects.create(title="Own", creator=self.colleague)
        query = f"""mutation {{ startExtractForDoc(
            documentId: "{gid(document)}", fieldsetId: "{gid(self.schema)}") {{ ok }} }}"""
        with patch(RUN), self.captureOnCommitCallbacks(execute=True):
            result = execute_as(self.colleague, query)
        self.assertTrue(result["startExtractForDoc"]["ok"])

    def test_a_queued_run_ends_when_the_right_is_gone(self):
        self.own.documents.add(*self.documents)
        with patch(
            "opencontractserver.tasks.extract_orchestrator_tasks.dispatch_extract_cells"
        ) as dispatch:
            run_extract(self.own.pk, self.colleague.pk)
            dispatch.assert_not_called()
            # It does not look as if it still ran, until somebody starts it again.
            self.own.refresh_from_db()
            self.assertEqual(self.own.error, ExtractService.NOT_RUN)
            grant(self.colleague, self.corpus, [P.READ, P.UPDATE])
            with patch(RUN):
                ExtractService.start(self.colleague, self.own.pk)
            self.own.refresh_from_db()
            self.assertIsNone(self.own.error)
            run_extract(self.own.pk, self.colleague.pk)
            dispatch.assert_called_once()
            # The start of somebody else waited for longer, and is refused only now.
            grant(self.admin, self.own, [P.READ, P.UPDATE])
            run_extract(self.own.pk, self.admin.pk)
            dispatch.assert_called_once()
            self.own.refresh_from_db()
            self.assertEqual(self.own.error, ExtractService.NOT_RUN)
            mark_extract_complete(self.own.pk)
            self.own.refresh_from_db()
            self.assertIsNotNone(self.own.finished)
            self.assertIsNone(self.own.error)
            run_extract(self.own.pk, self.admin.pk)  # And one that waited even longer.
            dispatch.assert_called_once()
        self.own.refresh_from_db()
        self.assertIsNone(self.own.error)


class StartingAnAnalysisTests(RunCase):
    def by_mutation(self, user, document=None) -> bool:
        named = f'documentId: "{gid(document)}", ' if document else ""
        query = f"""mutation {{ startAnalysisOnDoc({named}
            corpusId: "{gid(self.corpus)}", analyzerId: "{gid(self.analyzer)}"
        ) {{ ok }} }}"""
        with patch(ANALYZE):
            return execute_as(user, query)["startAnalysisOnDoc"]["ok"]

    def by_agent(self, user, document=None) -> bool:
        ids = [document.pk] if document else None
        try:
            with patch(ANALYZE):
                start_analysis(
                    corpus_id=self.corpus.pk,
                    analyzer_id=self.analyzer.pk,
                    user_id=user.pk,
                    document_ids=ids,
                )
        except (PermissionError, ValueError):
            return False
        return True

    def assert_may_run(self, user, expected, document=None):
        for way in (self.by_mutation, self.by_agent):
            with self.subTest(way.__name__, user=user.username, document=document):
                before = Analysis.objects.count()
                self.assertEqual(way(user, document), expected)
                self.assertEqual(Analysis.objects.count(), before + expected)

    def test_an_editor_and_an_administrator_who_can_read_it(self):
        self.assert_may_run(self.owner, True)
        self.assert_may_run(self.colleague, False)
        # Running analyzers is a part of running the installation.
        self.assert_may_run(self.admin, True)
        grant(self.admin, self.corpus, [])
        self.assert_may_run(self.admin, False)

    @enforced
    def test_a_legal_hold_stops_administrators_as_well(self):
        names = ["corpuses.update_corpus"]
        barriers.hold("Hold", objects=[self.corpus], permissions=names)
        self.assert_may_run(self.admin, False)

    def test_a_choice_of_documents_stays_one(self):
        """Nothing chosen is not everything."""
        pks = [document.pk for document in self.documents]
        for chosen, expected in ((iter(pks[:1]), pks[:1]), ([], None)):
            started = Analysis(pk=1, analyzer=self.analyzer, creator=self.owner)
            with (
                self.subTest(expected),
                patch(
                    "opencontractserver.tasks.corpus_tasks.process_analyzer",
                    return_value=started,
                ) as analyze,
            ):
                result = AnalysisLifecycleService.start_document_analysis(
                    self.owner,
                    analyzer_pk=self.analyzer.pk,
                    corpus_pk=self.corpus.pk,
                    document_pks=chosen,
                )
                self.assertEqual(result.ok, expected is not None)
                self.assertEqual(analyze.called, expected is not None)
                if expected is not None:
                    given = analyze.call_args.kwargs["document_ids"]
                    self.assertEqual(given, expected)

    def test_a_document_that_is_named_takes_read_of_its_own(self):
        grant(self.colleague, self.corpus, [P.READ, P.UPDATE])
        document = self.documents[0]
        self.assert_may_run(self.colleague, False, document)
        grant(self.colleague, document, [P.READ])
        self.assert_may_run(self.colleague, True, document)


class ThreadCase:
    def set_up_thread(self):
        self.owner = User.objects.create_user("thread-owner")
        self.member = User.objects.create_user("thread-member")
        self.corpus = Corpus.objects.create(title="Matter", creator=self.owner)
        grant(self.member, self.corpus, [P.READ])
        self.thread = Conversation.objects.create(
            title="Rent",
            chat_with_corpus=self.corpus,
            conversation_type=ConversationTypeChoices.THREAD,
            creator=self.owner,
        )
        self.agent = AgentConfiguration.objects.create(
            name="Helper", system_instructions="x", scope="GLOBAL", creator=self.owner
        )

    def write(self, user) -> ChatMessage:
        return ChatMessage.objects.create(
            conversation=self.thread, msg_type="HUMAN", content="x", creator=user
        )


class RemovingAMessageTests(ThreadCase, TestCase):
    def setUp(self):
        self.set_up_thread()

    def by_mutation(self, user, message) -> bool:
        query = f"""mutation {{ deleteMessage(
            messageId: "{to_global_id("MessageType", message.pk)}") {{ ok }} }}"""
        return execute_as(user, query)["deleteMessage"]["ok"]

    def by_agent(self, user, message) -> bool:
        try:
            delete_message(message.pk, "Off topic", user.pk)
        except (PermissionError, ValueError):
            return False
        return True

    def test_whoever_may_remove_it_may_have_an_agent_do_it(self):
        for remove in (self.by_mutation, self.by_agent):
            for user, author, expected in (
                (self.member, self.owner, False),
                (self.member, self.member, True),
                (self.owner, self.member, True),
            ):
                message = self.write(author)
                with self.subTest(remove.__name__, user=user, author=author):
                    self.assertEqual(remove(user, message), expected)
                    message = ChatMessage.all_objects.get(pk=message.pk)
                    self.assertEqual(message.deleted_at is not None, expected)

    def test_an_agent_leaves_a_record_with_its_reason(self):
        for author in (self.member, self.owner):
            message = self.write(author)
            self.assertTrue(self.by_agent(self.owner, message))
            action = ModerationAction.objects.get(message=message)
            self.assertEqual(action.reason, "Off topic")
            self.assertEqual(action.moderator, self.owner)

    def test_what_an_agent_posts_asks_no_other_agent(self):
        text = f"[@Helper](/agents/{self.agent.slug})"
        with (
            patch(
                "opencontractserver.tasks.agent_tasks.trigger_agent_responses_for_message"
            ) as trigger,
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = add_thread_message(
                self.thread.pk, text, self.agent.pk, self.member.pk
            )
        trigger.delay.assert_not_called()
        message = ChatMessage.objects.get(pk=result["message_id"])
        self.assertEqual(
            (message.msg_type, message.agent_configuration, message.creator),
            ("LLM", self.agent, self.member),
        )


class OfferedToolTests(RunData, TransactionTestCase):
    """An agent is offered what its person may do, and is asked for the same again."""

    def setUp(self):
        self.fill()
        self.thread = Conversation.objects.create(
            title="Rent",
            chat_with_corpus=self.corpus,
            conversation_type=ConversationTypeChoices.THREAD,
            creator=self.colleague,
        )

    def use(self, user, name, **arguments) -> bool:
        """Whether an agent for the corpus gets the tool, and whether a call goes through.
        Both have to give one answer."""
        tool = ToolFunctionRegistry.get().to_core_tool(name)
        assert tool is not None
        offered = async_to_sync(_usable_tools)(
            [tool], user_id=user.pk, resource=self.corpus, corpus=self.corpus
        )
        deps = PydanticAIDependencies(
            user_id=user.pk, corpus_id=self.corpus.pk, skip_approval_gate=True
        )
        inject = build_inject_params_for_context(
            tool, corpus_id=self.corpus.pk, user_id=user.pk
        )
        call = PydanticAIToolWrapper(tool, inject_params=inject).callable_function
        try:
            answer = async_to_sync(call)(SimpleNamespace(deps=deps), **arguments)
        except PermissionError:
            went_through = False
        else:
            # Other errors come back as text for the model.
            self.assertIsInstance(answer, dict, answer)
            went_through = True
        self.assertEqual(bool(offered), went_through, name)
        return went_through

    def test_starting_a_run(self):
        runs: dict[str, dict[str, Any]] = {
            "start_extract": {"fieldset_id": self.schema.pk},
            "start_analysis": {"analyzer_id": self.analyzer.pk},
        }
        for user, rights, expected in (
            (self.colleague, [P.READ], set()),
            (self.colleague, [P.READ, P.UPDATE], set(runs)),
            (self.admin, [P.READ], {"start_analysis"}),
        ):
            grant(user, self.corpus, rights)
            with patch(RUN), patch(ANALYZE), self.subTest(user=user, rights=rights):
                for document in self.documents:
                    grant(user, document, [P.READ])
                done = {
                    name for name, call in runs.items() if self.use(user, name, **call)
                }
                self.assertEqual(done, expected)

    def test_writing_in_a_thread_takes_no_right_on_the_corpus(self):
        """Whoever started it moderates it, and its readers write in it."""
        agent = AgentConfiguration.objects.create(
            name="Helper", system_instructions="x", scope="GLOBAL", creator=self.owner
        )
        post: dict[str, Any] = {"content": "x", "agent_config_id": agent.pk}
        calls = {
            "lock_thread": {"reason": "x"},
            "unlock_thread": {"reason": "x"},
            "add_thread_message": post,
        }
        for name, arguments in calls.items():
            with self.subTest(name):
                thread = self.thread.pk
                self.assertTrue(
                    self.use(self.colleague, name, thread_id=thread, **arguments)
                )
        self.assertEqual(self.thread.chat_messages.count(), 1)


@skipUnless(connection.vendor == "postgresql", "SQLite has no row locks")
class WaitingForAThreadTests(ThreadCase, TransactionTestCase):
    """Two people change a thread at once. The second looks at what the first has done."""

    def setUp(self):
        self.set_up_thread()

    def meanwhile(self, first, second):
        """What ``second`` says, which starts while ``first`` is not committed yet."""

        def on_a_connection_of_its_own():
            try:
                return second()
            finally:
                connection.close()

        with ThreadPoolExecutor(1) as pool:
            with transaction.atomic():
                first()
                answer = pool.submit(on_a_connection_of_its_own)
                wait_for_a_blocked_query()
                self.assertFalse(answer.done())
            return answer.result(timeout=10)

    def test_an_agent_does_not_post_in_a_thread_that_is_being_locked(self):
        before = self.thread.chat_messages.count()
        with self.assertRaisesRegex(ValueError, "is locked"):
            self.meanwhile(
                lambda: self.thread.lock(self.owner),
                lambda: add_thread_message(
                    self.thread.pk, "x", self.agent.pk, self.member.pk
                ),
            )
        self.assertEqual(self.thread.chat_messages.count(), before)

    def test_two_agents_lock_it_once(self):
        result = self.meanwhile(
            lambda: lock_thread(self.thread.pk, "", self.owner.pk),
            lambda: lock_thread(self.thread.pk, "", self.owner.pk),
        )
        self.assertEqual(result["message"], "Thread is already locked")
        self.assertEqual(ModerationAction.objects.count(), 1)

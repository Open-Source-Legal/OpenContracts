"""What an agent tool returns has to be something that a model can be sent."""

from typing import Any, get_type_hints
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.core.files.base import ContentFile
from django.test import SimpleTestCase, TransactionTestCase
from pydantic import TypeAdapter
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from opencontractserver.agents.models import AgentActionResult
from opencontractserver.annotations.models import Note
from opencontractserver.corpuses.models import Corpus, CorpusAction
from opencontractserver.documents.models import Document
from opencontractserver.llms import agents
from opencontractserver.llms.agents.pydantic_ai_agents import _build_tools_from_registry
from opencontractserver.llms.tools.core_tools import get_corpus_description
from opencontractserver.llms.tools.pydantic_ai_tools import PydanticAIDependencies
from opencontractserver.llms.tools.tool_registry import (
    AVAILABLE_TOOLS,
    ToolFunctionRegistry,
)
from opencontractserver.tasks.agent_tasks import run_agent_corpus_action
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.users.models import User
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

BUILD_MODEL = "opencontractserver.llms.agents.pydantic_ai_agents.abuild_agent_model"


def scripted(*calls):
    """A model that makes ``calls`` in turn, then repeats what it was told last."""
    remaining = [ToolCallPart(name, arguments) for name, arguments in calls]

    def respond(messages, info):
        if remaining:
            return ModelResponse(parts=[remaining.pop(0)])
        told = " ".join(str(part.content) for part in messages[-1].parts)
        return ModelResponse(parts=[TextPart(told)])

    return FunctionModel(respond)


class DeclaredResultTests(SimpleTestCase):
    def test_every_registered_tool_declares_a_serializable_result(self):
        """Pydantic refuses to describe a Django model or an undeclared class."""
        registry = ToolFunctionRegistry.get()
        for tool in AVAILABLE_TOOLS:
            entry = registry.resolve(tool.name)
            if entry is None:  # Built by the agent factory, not the registry.
                continue
            with self.subTest(tool=tool.name):
                hints = get_type_hints(entry.async_func)
                self.assertIn("return", hints)
                TypeAdapter(hints["return"]).json_schema()


class ToolRunTests(TransactionTestCase):
    """Tools from the registry, called by an agent on a scripted model."""

    def setUp(self):
        self.user = User.objects.create_user(username="writer")
        self.corpus = Corpus.objects.create(title="Deals", creator=self.user)
        self.document, _, _ = self.corpus.import_content(
            content=b"Rent is 10",
            user=self.user,
            path="/lease.txt",
            filename="lease.txt",
            file_type="text/plain",
        )

    def run_tool(self, name, document=None, **arguments):
        """Return what the model is told after calling the tool ``name``."""
        context = {
            "user_id": self.user.pk,
            "corpus_id": self.corpus.pk,
            "document_id": document.pk if document else None,
        }
        agent = Agent(
            scripted((name, arguments)),
            deps_type=PydanticAIDependencies,
            tools=_build_tools_from_registry([name], **context),
        )
        deps = PydanticAIDependencies(**context, skip_approval_gate=True)
        return async_to_sync(agent.run)("Go", deps=deps).output

    def test_an_agent_can_be_built_with_every_registered_tool(self):
        names = {
            tool.name
            for tool in AVAILABLE_TOOLS
            if ToolFunctionRegistry.get().to_core_tool(tool.name)
        }
        tools = _build_tools_from_registry(sorted(names), user_id=self.user.pk)
        self.assertEqual(len(tools), len(names))
        Agent(scripted(), deps_type=PydanticAIDependencies, tools=tools)

    def test_searching_for_text_returns_the_matches(self):
        Document.objects.filter(pk=self.document.pk).update(
            txt_extract_file=self.document.txt_extract_file.storage.save(
                "lease.txt", ContentFile(b"Rent is 10")
            )
        )
        told = self.run_tool(
            "search_exact_text", self.document, search_strings=["Rent is"]
        )
        self.assertIn("exact_text_plain", told)

    def test_adding_a_note_returns_its_id(self):
        told = self.run_tool(
            "add_document_note", self.document, title="Rent", content="Rent is 10"
        )
        note = Note.objects.get()
        self.assertEqual(told, str({"note_id": note.pk}))
        self.assertEqual(
            (note.document, note.corpus, note.creator, note.content),
            (self.document, self.corpus, self.user, "Rent is 10"),
        )

    def test_updating_a_note_returns_its_version(self):
        note = Note.objects.create(
            document=self.document,
            corpus=self.corpus,
            creator=self.user,
            title="Rent",
            content="Rent is 10",
        )

        def update(content):
            return self.run_tool(
                "update_document_note",
                self.document,
                note_id=note.pk,
                new_content=content,
            )

        told = update("Rent is 12")
        note.refresh_from_db()
        self.assertEqual(note.content, "Rent is 12")
        latest = note.revisions.order_by("-version").first()
        self.assertEqual(told, str({"version": latest.version}))
        self.assertEqual(update("Rent is 12"), str({"version": None}))

    def chat(self, name, document=None, **arguments):
        """The same in a chat, whose agent wraps the write tools itself."""

        async def run():
            options: dict[str, Any] = {
                "user_id": self.user.pk,
                "skip_approval_gate": True,
            }
            model = scripted((name, arguments))
            with patch(BUILD_MODEL, AsyncMock(return_value=model)):
                if document is None:
                    agent = await agents.for_corpus(self.corpus.pk, **options)
                else:
                    agent = await agents.for_document(
                        document.pk, self.corpus.pk, **options
                    )
            return (await agent.chat("Go")).content

        return async_to_sync(run)()

    def test_a_chat_is_told_the_same_about_notes(self):
        told = self.chat(
            "add_document_note", self.document, title="Rent", content="Rent is 10"
        )
        note = Note.objects.get()
        self.assertEqual(told, str({"note_id": note.pk}))
        self.assertEqual((note.corpus, note.creator), (self.corpus, self.user))

        told = self.chat(
            "update_document_note",
            self.document,
            note_id=note.pk,
            new_content="Rent is 12",
        )
        note.refresh_from_db()
        self.assertEqual(note.content, "Rent is 12")
        latest = note.revisions.order_by("-version").first()
        self.assertEqual(told, str({"version": latest.version}))

    def test_updating_a_corpus_description_returns_its_version(self):
        name = "update_corpus_description"
        for version, call in enumerate((self.run_tool, self.chat), start=1):
            with self.subTest(call=call.__name__):
                text = f"Leases, edition {version}"
                self.assertEqual(
                    call(name, new_content=text), str({"version": version})
                )
                self.assertEqual(
                    get_corpus_description(self.corpus.pk, user_id=self.user.pk), text
                )
                self.assertEqual(call(name, new_content=text), str({"version": None}))

    def test_a_corpus_description_outlives_the_account_of_its_owner(self):
        self.run_tool("update_corpus_description", new_content="Leases")
        reader = User.objects.create_user(username="reader")
        set_permissions_for_obj_to_user(reader, self.corpus, [PermissionTypes.READ])
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        self.assertEqual(
            get_corpus_description(self.corpus.pk, user_id=reader.pk), "Leases"
        )

    def test_a_document_action_adds_one_note_and_completes(self):
        action = CorpusAction.objects.create(
            name="Summarise",
            corpus=self.corpus,
            creator=self.user,
            trigger="add_document",
            task_instructions="Add a note",
        )
        model = scripted(
            ("add_document_note", {"title": "Rent", "content": "Rent is 10"})
        )
        with patch(BUILD_MODEL, AsyncMock(return_value=model)):
            run_agent_corpus_action.apply(
                args=(action.pk, self.document.pk, self.user.pk), throw=False
            )
        note = Note.objects.get()
        result = AgentActionResult.objects.get(corpus_action=action)
        self.assertEqual(result.status, AgentActionResult.Status.COMPLETED)
        self.assertEqual(result.agent_response, str({"note_id": note.pk}))

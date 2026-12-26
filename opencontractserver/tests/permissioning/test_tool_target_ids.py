"""Every id a model can pass to a tool is checked for the person it works for.

``_check_target_permissions`` does that before a tool runs, by the name of the
parameter. A new parameter with another name would go unchecked, and the tool may
not look either. This walks the registry and lists the parameters it leaves alone.
"""

import inspect
from types import SimpleNamespace
from typing import Any

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import TestCase

from opencontractserver.constants.tools import TOOL_ACTOR_IDENTITY_PARAMS
from opencontractserver.llms.tools.pydantic_ai_tools import _check_target_permissions
from opencontractserver.llms.tools.tool_registry import ToolFunctionRegistry

# Filled in from the run, never by the model (``build_inject_params_for_context``).
INJECTED = TOOL_ACTOR_IDENTITY_PARAMS | {"corpus_action_id", "conversation_id"}

# The tool asks a service, or looks only among what this person can already see.
CHECKED_BY_THE_TOOL = {
    ("create_markdown_link", "entity_id"),  # Checked when ``entity_type`` is given.
    ("create_or_update_text_document", "folder_id"),
    ("find_documents_citing", "document_id"),
    ("get_document_references", "document_id"),
    ("get_reference_neighborhood", "focus_document_id"),
    ("move_document", "target_folder_id"),
    ("read_reference_target", "target_document_id"),
    ("search_corpus_documents", "folder_id"),
    ("start_analysis", "analyzer_id"),
    ("start_analysis", "document_ids"),
    ("start_extract", "document_ids"),
    ("start_extract", "fieldset_id"),
}


class ToolTargetIdTests(TestCase):
    def test_no_tool_takes_an_id_that_nobody_checks(self):
        user = get_user_model().objects.create_user(username="tool-caller")
        ctx: Any = SimpleNamespace(
            deps=SimpleNamespace(document_id=None, corpus_id=None, run_scope=None)
        )
        check = async_to_sync(_check_target_permissions)
        missing = 999_999_999
        unchecked = set()
        seen = 0
        for name, entry in ToolFunctionRegistry.get()._entries.items():
            tool: Any = SimpleNamespace(
                name=name, writes_document=entry.definition.requires_write_permission
            )
            for parameter in inspect.signature(entry.async_func).parameters:
                words = parameter.split("_")
                if parameter in INJECTED or not {"id", "ids", "pk"}.intersection(words):
                    continue
                seen += 1
                value = [missing] if words[-1] == "ids" else missing
                try:
                    check(ctx, user, {parameter: value}, tool=tool)
                except PermissionError:
                    continue
                unchecked.add((name, parameter))
        self.assertGreater(seen, len(CHECKED_BY_THE_TOOL))
        self.assertEqual(unchecked, CHECKED_BY_THE_TOOL)

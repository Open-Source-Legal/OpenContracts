"""Who may set up a corpus action, and what one of its runs may do.

``CorpusActionService`` has these questions. They are in a file of their own because the
services for analyses and the jobs ask them too.
"""

from __future__ import annotations

import logging
from typing import Any

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q

from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
)
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
    CorpusActionExecution,
    CorpusActionTrigger,
)
from opencontractserver.documents.models import Document
from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.shared.services.authorization.corpuses import active_paths
from opencontractserver.shared.services.authorization.other_rules import also_decides
from opencontractserver.shared.services.authorization.roles import site_admin
from opencontractserver.shared.services.base import BaseService
from opencontractserver.types.enums import PermissionTypes

logger = logging.getLogger(__name__)


class CorpusActionRules(BaseService):
    """See the module."""

    @classmethod
    def can_manage(cls, user: Any, corpus: Any) -> bool:
        """Whoever edits a corpus sets up what runs in it, and runs that."""
        return bool(
            user and corpus and cls.user_has(corpus, user, PermissionTypes.UPDATE)
        )

    @classmethod
    def setups_shown(cls, rows, user):
        """Actions whose instructions and tools ``user`` may read.

        That an editor of the corpus sees an action, to delete it, is not enough.
        """
        corpuses = without_tree_walk(cls.filter_visible(Corpus, user))
        return rows.filter(cls.by_own_rights(rows.model, user), corpus__in=corpuses)

    @classmethod
    def can_use_resource(cls, user, resource, corpus_id, *, global_action=False):
        """An action or a run may use a schema, analyzer or agent that is switched on.

        One bound to a corpus cannot be used on another.
        """
        bound_id = getattr(resource, "corpus_id", None)
        if bound_id is not None and (global_action or bound_id != corpus_id):
            return False
        if getattr(resource, "disabled", False) or not getattr(
            resource, "is_active", True
        ):
            return False
        return cls.user_has(resource, user, PermissionTypes.READ)

    @staticmethod
    def applies_to(action, corpus_id):
        """Whether ``action`` works on this corpus: its own, or any if it is for all."""
        return action.run_on_all_corpuses or action.corpus_id == corpus_id

    @classmethod
    def configuration_allowed(cls, action):
        """Automation is delegated by the installer, even when another user triggers it."""
        owner = action.creator
        if action.run_on_all_corpuses and not site_admin(owner):
            return False
        if not cls.can_manage(owner, action.corpus):
            return False
        return all(
            cls.can_use_resource(
                owner,
                resource,
                action.corpus_id,
                global_action=action.run_on_all_corpuses,
            )
            for resource in (action.fieldset, action.analyzer, action.agent_config)
            if resource is not None
        )

    @classmethod
    def can_start(cls, user, action):
        """Manual invocations need the action's own READ in addition to corpus access.

        That an editor of the corpus sees an action, to delete it, is not enough.
        """
        return cls._may_start(user, action) and cls.configuration_allowed(action)

    @classmethod
    def _may_start(cls, user, action):
        return cls.can_manage(user, action.corpus) and cls.has_own_rights(
            user, action, PermissionTypes.READ
        )

    @classmethod
    def start_or_refuse(cls, user, action):
        """``can_start`` before a run. Leaves a record if it is for want of a right, and not
        because the action is set up in a way that nobody can run."""
        if not cls._may_start(user, action):
            cls.refused(user, action, PermissionTypes.UPDATE)
        return cls.can_start(user, action)

    @staticmethod
    def tools_needing_approval(names):
        """Those of ``names`` that stop for a person: marked so in the registry, or not in
        it at all, like the tools that an agent brings itself."""
        # Here and below: the tools import services.
        from opencontractserver.llms.tools.tool_registry import (
            TOOLS_REQUIRING_APPROVAL,
            get_tool_names,
        )

        names = set(names)
        return names & TOOLS_REQUIRING_APPROVAL | names - set(get_tool_names())

    @classmethod
    def runnable_tools(cls, action, names):
        """The tools an unattended run of ``action`` may use, in order.

        Nobody is there to answer an approval prompt, so a tool that needs one runs
        only if it was authorized in advance. ``pre_authorized_tools`` lists those.
        Left empty, everything in ``names`` is authorized, except for the tools its
        agent marks as needing permission every time. For a thread action ``names``
        includes the moderation tools, whether or not its agent lists them.
        """
        from opencontractserver.llms.tools.tool_registry import ToolFunctionRegistry

        def canonical(tools):
            registry = ToolFunctionRegistry.get()
            return list(dict.fromkeys(map(registry.canonical_name, tools or [])))

        names = canonical(names)
        marked = set(
            canonical(getattr(action.agent_config, "permission_required_tools", None))
        )
        authorized = set(canonical(action.pre_authorized_tools)) or set(names) - marked
        gated = cls.tools_needing_approval(names) | marked
        return [name for name in names if name not in gated or name in authorized]

    @classmethod
    def triggered_actions(cls, corpus_id, trigger):
        """The actions that ``trigger`` starts in a corpus, and that may still run there."""
        rows = CorpusAction.objects.filter(
            Q(run_on_all_corpuses=False, corpus_id=corpus_id)
            | Q(run_on_all_corpuses=True),
            disabled=False,
            creator__is_active=True,
        )
        if trigger:
            rows = rows.filter(trigger=trigger)
        else:
            rows = rows.filter(
                trigger__in=(
                    CorpusActionTrigger.ADD_DOCUMENT,
                    CorpusActionTrigger.EDIT_DOCUMENT,
                )
            )
        for action in rows.select_related(
            "creator", "corpus", "agent_config", "analyzer", "fieldset"
        ):
            if cls.configuration_allowed(action):
                yield action
            else:
                logger.info(
                    "CorpusAction %s skipped: its installer may not run it, or its "
                    "analyzer, fieldset or agent is unavailable or switched off.",
                    action.pk,
                )

    @classmethod
    def thread_in_scope(cls, user, corpus_id, conversation_id, message_id=None):
        """The thread of a corpus, and the message in it, if ``user`` can read both.

        ``(None, None)`` otherwise.
        """
        thread = (
            cls.filter_visible(Conversation, user)
            .filter(
                pk=conversation_id,
                chat_with_corpus_id=corpus_id,
                conversation_type=ConversationTypeChoices.THREAD,
            )
            .first()
        )
        if thread is None:
            return None, None
        message = None
        if message_id is not None:
            message = (
                cls.filter_visible(ChatMessage, user)
                .filter(pk=message_id, conversation=thread)
                .first()
            )
            if message is None:
                return None, None
        return thread, message

    @classmethod
    @transaction.atomic
    def claim_agent_job(
        cls,
        action_id,
        user_id,
        execution_id,
        *,
        document_id=None,
        conversation_id=None,
        message_id=None,
        manual=False,
    ):
        """Claim an authorized delivery before returning control to the worker.

        Hold the execution lock only through the transition to RUNNING. Celery
        retries may restart a failed attempt, but duplicate deliveries must not
        restart running, completed or skipped executions.
        """
        execution = None
        if execution_id is not None:
            execution = (
                CorpusActionExecution.objects.select_for_update(of=("self",))
                .filter(
                    pk=execution_id,
                    status__in=(
                        CorpusActionExecution.Status.QUEUED,
                        CorpusActionExecution.Status.FAILED,
                    ),
                    creator_id=user_id,
                    corpus_action_id=action_id,
                    document_id=document_id,
                    conversation_id=conversation_id,
                    message_id=message_id,
                    action_type=CorpusActionExecution.ActionType.AGENT,
                )
                .select_related("corpus")
                .first()
            )
            if execution is None:
                return None
        user = get_user_model().objects.filter(pk=user_id, is_active=True).first()
        action = (
            CorpusAction.objects.select_related("creator", "corpus", "agent_config")
            .filter(pk=action_id, disabled=False)
            .first()
        )
        if user and action and action.is_agent_action:
            target = execution.corpus if execution else action.corpus
            batch = (
                execution is not None
                and execution.trigger == CorpusActionTrigger.MANUAL_BATCH
            )
            if manual or batch:
                allowed = (
                    (batch or site_admin(user))
                    and target.pk == action.corpus_id
                    and cls.can_start(user, action)
                )
            else:
                allowed = (
                    cls.applies_to(action, target.pk)
                    and (execution is None or execution.trigger == action.trigger)
                    and cls.configuration_allowed(action)
                )
            if allowed and cls.user_has(target, user, PermissionTypes.READ):
                if document_id is not None:
                    in_scope = (
                        active_paths(target.pk)
                        .filter(
                            document_id=document_id,
                            document__in=cls.filter_visible(Document, user),
                        )
                        .exists()
                    )
                else:
                    thread, _ = cls.thread_in_scope(
                        user, target.pk, conversation_id, message_id
                    )
                    in_scope = thread is not None
                if in_scope:
                    if execution is not None:
                        execution.mark_started()
                    return execution, target.pk
        if (
            execution is not None
            and execution.status == CorpusActionExecution.Status.QUEUED
        ):
            execution.mark_skipped(reason="Action or input no longer available.")
        return None


also_decides(
    "corpuses.Corpus",
    "run its actions",
    "corpuses/services/action_rules.py::can_manage",
    CorpusActionRules.can_manage,
)
also_decides(
    "corpuses.CorpusAction",
    "start it",
    "corpuses/services/action_rules.py::can_start",
    lambda user, action: not action.disabled
    and CorpusActionRules.can_start(user, action),
)

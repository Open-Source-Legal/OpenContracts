"""Authorizations for configuring actions and processing their events."""

import logging
from collections.abc import Iterable
from dataclasses import dataclass

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q

from opencontractserver.annotations.models import Annotation, Note
from opencontractserver.constants.tools import (
    ACTOR_SCOPED_TOOLS,
    CORPUS_CREATING_TOOLS,
)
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
from opencontractserver.types.enums import PermissionTypes as P

from . import refused
from .actions import components
from .corpuses import active_paths
from .ethical_walls import fence
from .retrieval import retrievable
from .roles import site_admin
from .sources import source_visible
from .standard import (
    authorized,
    authorized_rows,
    holds,
    readable,
    readable_rows,
)

logger = logging.getLogger(__name__)


def can_manage(user, corpus):
    return bool(user and corpus and corpus.user_can(user, P.UPDATE))


def _by_own_rights(model, user):
    """READ on the action itself and on its corpus."""
    return readable(model, user) & Q(corpus__in=readable_rows(Corpus, user))


def setups_shown(rows, user):
    """Actions whose instructions and tools ``user`` may read.

    That an editor of the corpus sees an action, to delete it, is not enough.
    """
    return rows.filter(_by_own_rights(rows.model, user))


def actions_shown(rows, user):
    """By rights of their own and READ on the corpus, and to whoever may delete them."""
    deletable = Q(corpus__in=authorized_rows(Corpus, user, P.UPDATE))
    if not site_admin(user):
        deletable &= Q(run_on_all_corpuses=False)
    return rows.filter(
        _by_own_rights(rows.model, user) | (deletable & fence(rows.model, user))
    )


def can_change_action(user, action, verb):
    """Deleting takes UPDATE on the corpus, whoever set the action up.

    One that runs on all corpuses is for site administrators. Anything else takes
    rights on the action itself.
    """
    wanted = components(verb)
    if P.DELETE in wanted:
        if action.run_on_all_corpuses and not site_admin(user):
            return False
        if not action.corpus.user_can(user, P.UPDATE):
            return False
    return all(holds(user, action, needed) for needed in wanted - {P.DELETE})


def changeable_actions(rows, user, verb):
    """``can_change_action`` for many of them, as a query."""
    wanted = components(verb)
    if P.DELETE in wanted:
        rows = rows.filter(corpus__in=authorized_rows(Corpus, user, P.UPDATE))
        if not site_admin(user):
            rows = rows.filter(run_on_all_corpuses=False)
    for needed in wanted - {P.DELETE}:
        rows = rows.filter(authorized(rows.model, user, needed))
    return rows


def can_use_resource(user, resource, corpus_id, *, global_action=False):
    """An action or a run may use a schema, analyzer or agent that is switched on.

    One bound to a corpus cannot be used on another.
    """
    bound_id = getattr(resource, "corpus_id", None)
    if bound_id is not None and (global_action or bound_id != corpus_id):
        return False
    if getattr(resource, "disabled", False) or not getattr(resource, "is_active", True):
        return False
    return resource.user_can(user, P.READ)


def applies_to(action, corpus_id):
    """Whether ``action`` works on this corpus: its own, or any if it is for all."""
    return action.run_on_all_corpuses or action.corpus_id == corpus_id


def configuration_allowed(action):
    """Automation is delegated by the installer, even when another user triggers it."""
    owner = action.creator
    if action.run_on_all_corpuses and not site_admin(owner):
        return False
    if not can_manage(owner, action.corpus):
        return False
    return all(
        can_use_resource(
            owner, resource, action.corpus_id, global_action=action.run_on_all_corpuses
        )
        for resource in (action.fieldset, action.analyzer, action.agent_config)
        if resource is not None
    )


def can_start(user, action):
    """Manual invocations need the action's own READ in addition to corpus access.

    That an editor of the corpus sees an action, to delete it, is not enough.
    """
    return _may_start(user, action) and configuration_allowed(action)


def _may_start(user, action):
    return can_manage(user, action.corpus) and holds(user, action, P.READ)


def start_or_refuse(user, action):
    """``can_start`` before a run. Leaves a record if it is for want of a right, and not
    because the action is set up in a way that nobody can run."""
    if not _may_start(user, action):
        refused(user, action, P.UPDATE)
    return can_start(user, action)


@dataclass(frozen=True)
class RunScope:
    """What one unattended agent run may reach.

    The run acts as ``actor_id``, whose event triggered it, on instructions
    written by ``installer_id``, and its answer is shown to everyone who can
    read the corpus. So it stays inside that corpus, and leaves out results of
    a private analysis or extract unless both of them can read it.
    ``thread_id`` is the discussion that triggered it, if any, and
    ``agent_config_id`` the agent it posts as.
    """

    corpus_id: int
    installer_id: int
    actor_id: int
    thread_id: int | None = None
    agent_config_id: int | None = None

    @property
    def installer(self):
        """The person whose instructions the run follows."""
        return get_user_model().objects.get(pk=self.installer_id)

    @property
    def is_installers_own(self) -> bool:
        """Whether whoever triggered the run also set up its action."""
        return self.actor_id == self.installer_id

    def allows_tool(self, name: str) -> bool:
        if name in CORPUS_CREATING_TOOLS:
            return False
        return self.is_installers_own or name not in ACTOR_SCOPED_TOOLS

    def _rows(self, model):
        documents = active_paths(self.corpus_id).values("document_id")
        # A thread about a document has a narrower audience than its corpus.
        threads = Conversation.objects.filter(
            Q(chat_with_document__isnull=True) | Q(pk=self.thread_id),
            chat_with_corpus_id=self.corpus_id,
            conversation_type=ConversationTypeChoices.THREAD,
        )
        if model is Corpus:
            return Corpus.objects.filter(pk=self.corpus_id)
        if model is Document:
            return Document.objects.filter(pk__in=documents)
        if model is Conversation:
            return threads
        if model is ChatMessage:
            return ChatMessage.objects.filter(conversation__in=threads)
        if model is Note:
            return Note.objects.filter(corpus_id=self.corpus_id, document__in=documents)
        if model is Annotation:
            # Only a private source needs the installer's READ. The admin behind
            # an installation-wide action may have none on the corpus itself.
            actor = get_user_model().objects.get(pk=self.actor_id)
            rows = retrievable(Annotation, actor, corpus_id=self.corpus_id)
            return rows.filter(source_visible(self.installer))
        return model.objects.none()

    def _found(self, model, ids: Iterable[int]) -> set[int]:
        return set(self._rows(model).filter(pk__in=ids).values_list("pk", flat=True))

    def covers(self, model, ids: Iterable[int]) -> bool:
        """Whether every row named in ``ids`` is inside the run's scope."""
        wanted = set(ids)
        return self._found(model, wanted) == wanted

    def filter_hits(self, hits: list[dict]) -> list[dict]:
        """Drop the annotation hits outside the scope. A search asks the actor only."""
        found = self._found(Annotation, [hit["annotation_id"] for hit in hits])
        return [hit for hit in hits if hit["annotation_id"] in found]


def tools_needing_approval(names):
    """Those of ``names`` that stop for a person: marked so in the registry, or not in
    it at all, like the tools that an agent brings itself."""
    # Here and below: the tools import ``RunScope`` from this module.
    from opencontractserver.llms.tools.tool_registry import (
        TOOLS_REQUIRING_APPROVAL,
        get_tool_names,
    )

    names = set(names)
    return names & TOOLS_REQUIRING_APPROVAL | names - set(get_tool_names())


def runnable_tools(action, names):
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
    gated = tools_needing_approval(names) | marked
    return [name for name in names if name not in gated or name in authorized]


def triggered_actions(corpus_id, trigger):
    rows = CorpusAction.objects.filter(
        Q(run_on_all_corpuses=False, corpus_id=corpus_id) | Q(run_on_all_corpuses=True),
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
        if configuration_allowed(action):
            yield action
        else:
            logger.info(
                "CorpusAction %s skipped: its installer may not run it, or its "
                "analyzer, fieldset or agent is unavailable or switched off.",
                action.pk,
            )


def thread_in_scope(user, corpus_id, conversation_id, message_id=None):
    thread = (
        Conversation.objects.visible_to_user(user)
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
            ChatMessage.objects.visible_to_user(user)
            .filter(pk=message_id, conversation=thread)
            .first()
        )
        if message is None:
            return None, None
    return thread, message


@transaction.atomic
def claim_agent_job(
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
                and can_start(user, action)
            )
        else:
            allowed = (
                applies_to(action, target.pk)
                and (execution is None or execution.trigger == action.trigger)
                and configuration_allowed(action)
            )
        if allowed and target.user_can(user, P.READ):
            if document_id is not None:
                in_scope = (
                    active_paths(target.pk)
                    .filter(
                        document_id=document_id,
                        document__in=Document.objects.visible_to_user(user),
                    )
                    .exists()
                )
            else:
                thread, _ = thread_in_scope(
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

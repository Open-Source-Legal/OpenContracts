"""Authorizations for configuring actions and processing their events."""

from django.db import transaction
from django.db.models import Q

from opencontractserver.types.enums import PermissionTypes as P

from .corpuses import active_paths
from .roles import site_admin


def can_manage(user, corpus, *, request=None):
    return bool(
        user
        and user.is_active
        and corpus
        and corpus.user_can(user, P.READ, request=request)
        and corpus.user_can(user, P.UPDATE, request=request)
    )


def can_use_resource(user, resource, corpus_id, *, global_action=False):
    """A corpus-bound schema or agent cannot be installed on another corpus."""
    bound_id = getattr(resource, "corpus_id", None)
    if bound_id is not None and (global_action or bound_id != corpus_id):
        return False
    return getattr(resource, "is_active", True) and resource.user_can(user, P.READ)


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


def can_start(user, action, *, request=None):
    """Manual invocations need the action's own READ in addition to corpus access."""
    return (
        can_manage(user, action.corpus, request=request)
        and action.user_can(user, P.READ, request=request)
        and configuration_allowed(action)
    )


def triggered_actions(corpus_id, trigger):
    from opencontractserver.corpuses.models import CorpusAction, CorpusActionTrigger

    rows = CorpusAction.objects.filter(
        Q(run_on_all_corpuses=False, corpus_id=corpus_id)
        | Q(run_on_all_corpuses=True, creator__is_superuser=True),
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


def thread_in_scope(user, corpus_id, conversation_id, message_id=None):
    from opencontractserver.conversations.models import (
        ChatMessage,
        Conversation,
        ConversationTypeChoices,
    )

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
    from django.contrib.auth import get_user_model

    from opencontractserver.corpuses.models import (
        CorpusAction,
        CorpusActionExecution,
        CorpusActionTrigger,
    )
    from opencontractserver.documents.models import Document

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
                (target.pk == action.corpus_id or action.run_on_all_corpuses)
                and (execution is None or execution.trigger == action.trigger)
                and configuration_allowed(action)
            )
        if allowed and target.user_can(user, P.READ):
            if document_id is not None:
                in_scope = (
                    active_paths(target.pk)
                    .filter(
                        document_id=document_id,
                        document__in=Document.objects.visible_to_user(
                            user, lightweight=True
                        ),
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

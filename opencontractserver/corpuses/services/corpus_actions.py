"""Setting up the actions of a corpus, and running them by hand."""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from functools import partial
from itertools import chain
from typing import TYPE_CHECKING, Any, NamedTuple

from django.db import IntegrityError, transaction
from django.utils import timezone

from opencontractserver.constants.corpus_actions import BATCH_RUN_MAX_DOCS
from opencontractserver.shared.services.authorization.corpus_actions import (
    can_use_resource,
    configuration_allowed,
    setups_shown,
    start_or_refuse,
)
from opencontractserver.shared.services.authorization.corpuses import active_paths
from opencontractserver.shared.services.authorization.other_rules import also_decides
from opencontractserver.shared.services.authorization.roles import administers, owns
from opencontractserver.shared.services.base import BaseService
from opencontractserver.shared.services.conventions import ServiceResult
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

if TYPE_CHECKING:
    from opencontractserver.agents.models import AgentConfiguration
    from opencontractserver.corpuses.models import (
        Corpus,
        CorpusAction,
        CorpusActionExecution,
        CorpusActionTemplate,
    )
    from opencontractserver.users.models import User

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BatchRunSummary:
    """Result envelope for ``CorpusActionService.batch_run_on_corpus``."""

    executions: list[CorpusActionExecution]
    queued_count: int
    skipped_already_run_count: int
    total_active_documents: int


class NewAgent(NamedTuple):
    """An agent to make together with the action that it is for."""

    name: str
    instructions: str
    description: str
    tools: list[str]


class CorpusActionService(BaseService):
    """Making, changing and running ``CorpusAction`` rows."""

    FOR_ADMINISTRATORS = (
        "Only site administrators can configure actions for all corpuses."
    )
    AGENT_SWITCHED_OFF = "The selected agent configuration is not active"
    RESOURCE_UNAVAILABLE = "Resource unavailable for this action scope."

    # IDOR-safe failure message: both "action doesn't exist" and
    # "action exists but you have no access to its corpus" return the same
    # string, so an attacker cannot enumerate corpus actions via differential
    # error responses.
    _NOT_FOUND_MESSAGE = "Corpus action not found."

    @staticmethod
    def with_readable_setup(user: Any, action_ids: Iterable[int]) -> set[int]:
        """The IDs of those whose instructions and tools ``user`` may read."""
        from opencontractserver.corpuses.models import CorpusAction

        rows = CorpusAction.objects.filter(pk__in=set(action_ids))
        return set(setups_shown(rows, user).values_list("pk", flat=True))

    @classmethod
    def readable_affected_objects(
        cls, user: Any, executions: Iterable[CorpusActionExecution]
    ) -> dict[Any, list[dict[str, Any]]]:
        """What each run made, by the ID of the run, as far as ``user`` can read it.

        An entry names a row and can repeat something from it, such as the name of a
        column. Whoever sees the run need not be able to open its extract. A row that is
        gone is left out as well, so nobody can tell it from a hidden one.
        """
        from opencontractserver.agents.models import AgentActionResult
        from opencontractserver.analyzer.models import Analysis
        from opencontractserver.conversations.models import Conversation
        from opencontractserver.extracts.models import Datacell, Extract

        # What the runs record, see ``CorpusActionExecution.add_affected_object``.
        models = {
            "agent_result": AgentActionResult,
            "analysis": Analysis,
            "conversation": Conversation,
            "datacell": Datacell,
            "extract": Extract,
        }
        recorded = {run.pk: run.affected_objects or [] for run in executions}
        named = defaultdict(set)
        for entry in chain.from_iterable(recorded.values()):
            if entry.get("type") in models:
                named[entry["type"]].add(entry.get("id"))
        readable = {
            kind: set(
                cls.filter_visible(models[kind], user)
                .filter(pk__in=pks - {None})
                .values_list("pk", flat=True)
            )
            for kind, pks in named.items()
        }
        return {
            pk: [
                entry
                for entry in entries
                if entry.get("type") not in models
                or entry.get("id") in readable[entry["type"]]
            ]
            for pk, entries in recorded.items()
        }

    @classmethod
    def create_action(
        cls,
        user: User,
        corpus_pk: Any,
        *,
        trigger: str,
        name: str | None = None,
        fieldset_pk: Any = None,
        analyzer_pk: Any = None,
        agent_config_pk: Any = None,
        new_agent: NewAgent | None = None,
        task_instructions: str | None = None,
        pre_authorized_tools: list | None = None,
        disabled: bool = False,
        run_on_all_corpuses: bool = False,
    ) -> ServiceResult[CorpusAction]:
        """A new action of a corpus. It takes CRUD there.

        It fills a schema, runs an analyzer, or has an agent follow ``task_instructions``:
        one that is there already, a ``new_agent``, or none in particular. Raises
        ``DoesNotExist`` for a schema, analyzer or agent that ``user`` cannot read.
        """
        from opencontractserver.agents.models import AgentConfiguration
        from opencontractserver.analyzer.models import Analyzer
        from opencontractserver.corpuses.models import Corpus, CorpusAction
        from opencontractserver.extracts.models import Fieldset

        corpus = cls.get_or_none(Corpus, corpus_pk, user, PermissionTypes.CRUD)
        if corpus is None:
            return ServiceResult.failure(
                "You don't have permission to create actions on this corpus"
            )
        if run_on_all_corpuses and not administers(
            user, CorpusAction, PermissionTypes.CREATE
        ):
            return ServiceResult.failure(cls.FOR_ADMINISTRATORS)
        error = cls._setup_error(
            trigger,
            fieldset_pk=fieldset_pk,
            analyzer_pk=analyzer_pk,
            agent_config_pk=agent_config_pk,
            new_agent=new_agent,
            task_instructions=task_instructions,
        )
        if error:
            return ServiceResult.failure(error)

        fieldset = analyzer = agent = None
        if fieldset_pk is not None:
            fieldset = cls._resource(user, Fieldset, fieldset_pk)
        if analyzer_pk is not None:
            analyzer = cls._resource(user, Analyzer, analyzer_pk)
        if agent_config_pk is not None:
            agent = cls._resource(user, AgentConfiguration, agent_config_pk)
            if not agent.is_active:
                return ServiceResult.failure(cls.AGENT_SWITCHED_OFF)
        resource = fieldset or analyzer or agent
        # A new agent belongs to this corpus, so an action for all of them cannot use it.
        if (run_on_all_corpuses and new_agent is not None) or (
            resource is not None
            and not can_use_resource(
                user, resource, corpus.pk, global_action=run_on_all_corpuses
            )
        ):
            return ServiceResult.failure(cls.RESOURCE_UNAVAILABLE)

        setup = {
            "name": name or "Corpus Action",
            "fieldset": fieldset,
            "analyzer": analyzer,
            "task_instructions": task_instructions or "",
            "pre_authorized_tools": pre_authorized_tools or [],
            "trigger": trigger,
            "disabled": disabled,
            "run_on_all_corpuses": run_on_all_corpuses,
        }
        if new_agent is None:
            return ServiceResult.success(
                cls._add(user, corpus, agent_config=agent, **setup)
            )
        with transaction.atomic():
            agent = cls._add_agent(user, corpus, new_agent)
            return ServiceResult.success(
                cls._add(user, corpus, agent_config=agent, **setup)
            )

    @classmethod
    def _setup_error(
        cls,
        trigger: str,
        *,
        fieldset_pk: Any,
        analyzer_pk: Any,
        agent_config_pk: Any,
        new_agent: NewAgent | None,
        task_instructions: str | None,
    ) -> str:
        """What does not fit together in a new action, or ``""``."""
        from opencontractserver.corpuses.models import CorpusActionTrigger

        if new_agent is not None:
            if not new_agent.name:
                return "inline_agent_name is required when create_agent_inline=True"
            if not new_agent.instructions:
                return (
                    "inline_agent_instructions is required when "
                    "create_agent_inline=True"
                )
            if not task_instructions:
                return "task_instructions is required when creating an agent action"
            if agent_config_pk is not None:
                return (
                    "Cannot provide both agent_config_id and create_agent_inline=True"
                )
            if trigger in (
                CorpusActionTrigger.NEW_THREAD,
                CorpusActionTrigger.NEW_MESSAGE,
            ) and (error := cls._moderator_error(new_agent.tools)):
                return error

        for_agent = agent_config_pk is not None or new_agent is not None
        for_run = fieldset_pk is not None or analyzer_pk is not None
        chosen = (fieldset_pk, analyzer_pk, agent_config_pk, new_agent)
        number = sum(each is not None for each in chosen)
        if number > 1:
            return (
                "Only one of fieldset_id, analyzer_id, "
                "agent_config_id, or create_agent_inline can be provided"
            )
        if number == 0 and not task_instructions:
            return (
                "Provide one of: fieldset_id, analyzer_id, agent_config_id, "
                "create_agent_inline, or task_instructions"
            )
        if for_agent and not task_instructions:
            return "task_instructions is required for agent actions"
        if for_run and task_instructions:
            return "task_instructions cannot be set on fieldset or analyzer actions"
        return ""

    @staticmethod
    def _moderator_error(tools: list[str]) -> str:
        """An agent that answers to threads and messages has the tools to moderate them,
        and no others."""
        from opencontractserver.llms.tools.tool_registry import (
            TOOL_REGISTRY,
            ToolCategory,
        )

        valid = {
            tool.name
            for tool in TOOL_REGISTRY
            if tool.category == ToolCategory.MODERATION
        }
        if not tools:
            return (
                "At least one tool is required for moderation agents. "
                f"Available moderation tools: {', '.join(sorted(valid))}"
            )
        if invalid := set(tools) - valid:
            return (
                f"Invalid tools for moderation agent: {', '.join(sorted(invalid))}. "
                f"Valid moderation tools: {', '.join(sorted(valid))}"
            )
        return ""

    @classmethod
    def _resource(cls, user: User, model: Any, pk: Any) -> Any:
        """A schema, analyzer or agent that ``user`` can read."""
        row = cls.get_or_none(model, pk, user)
        if row is None:
            raise model.DoesNotExist
        return row

    @staticmethod
    def _add(user: User, corpus: Corpus, **setup: Any) -> CorpusAction:
        from opencontractserver.corpuses.models import CorpusAction

        action = CorpusAction.objects.create(corpus=corpus, creator=user, **setup)
        set_permissions_for_obj_to_user(user, action, [PermissionTypes.CRUD])
        return action

    @staticmethod
    def _add_agent(user: User, corpus: Corpus, new: NewAgent) -> AgentConfiguration:
        """An agent of the corpus, for nobody else to see."""
        from opencontractserver.agents.models import AgentConfiguration

        agent = AgentConfiguration.objects.create(
            name=new.name,
            description=new.description or f"Moderator agent for {corpus.title}",
            system_instructions=new.instructions,
            available_tools=new.tools,
            permission_required_tools=[],
            badge_config={
                "icon": "shield",
                "color": "#6366f1",
                "label": "Moderator",
            },
            scope=AgentConfiguration.SCOPE_CORPUS,
            corpus=corpus,
            creator=user,
            is_active=True,
            is_public=False,
        )
        set_permissions_for_obj_to_user(user, agent, [PermissionTypes.CRUD])
        return agent

    @classmethod
    def update_action(
        cls,
        user: User,
        action_pk: Any,
        *,
        name: str | None = None,
        trigger: str | None = None,
        fieldset_pk: Any = None,
        analyzer_pk: Any = None,
        agent_config_pk: Any = None,
        task_instructions: str | None = None,
        pre_authorized_tools: list | None = None,
        disabled: bool | None = None,
        run_on_all_corpuses: bool | None = None,
    ) -> ServiceResult[CorpusAction]:
        """Change an action. What is ``None`` stays as it is.

        That is for whoever set it up, as long as they may change its corpus. Another
        schema, analyzer or agent takes the place of the one it had. Raises
        ``DoesNotExist`` for one that ``user`` cannot read.
        """
        from opencontractserver.agents.models import AgentConfiguration
        from opencontractserver.analyzer.models import Analyzer
        from opencontractserver.corpuses.models import CorpusAction
        from opencontractserver.extracts.models import Fieldset

        change = PermissionTypes.UPDATE
        action = cls.get_or_none(CorpusAction, action_pk, user)
        if action is None or cls.require_permission(action.corpus, user, change):
            return ServiceResult.failure("Corpus action not found")
        if not owns(user, action, change):
            return ServiceResult.failure("You can only update your own corpus actions")
        for_all = (
            action.run_on_all_corpuses
            if run_on_all_corpuses is None
            else run_on_all_corpuses
        )
        if for_all and not administers(user, action, change):
            return ServiceResult.failure(cls.FOR_ADMINISTRATORS)

        for field, value in (
            ("name", name),
            ("trigger", trigger),
            ("disabled", disabled),
            ("run_on_all_corpuses", run_on_all_corpuses),
        ):
            if value is not None:
                setattr(action, field, value)

        if fieldset_pk is not None:
            action.fieldset = cls._resource(user, Fieldset, fieldset_pk)
            action.analyzer = None
            action.agent_config = None
            action.task_instructions = ""
            action.pre_authorized_tools = []
        elif analyzer_pk is not None:
            action.analyzer = cls._resource(user, Analyzer, analyzer_pk)
            action.fieldset = None
            action.agent_config = None
            action.task_instructions = ""
            action.pre_authorized_tools = []
        elif agent_config_pk is not None:
            agent = cls._resource(user, AgentConfiguration, agent_config_pk)
            if not agent.is_active:
                return ServiceResult.failure(cls.AGENT_SWITCHED_OFF)
            if agent.pk != action.agent_config_id:
                # The list was chosen for the tools of the previous agent.
                action.pre_authorized_tools = []
            action.agent_config = agent
            action.fieldset = None
            action.analyzer = None

        # Before the model refuses it with an error about the field.
        for_agent = action.is_agent_action or agent_config_pk is not None
        if not for_agent and task_instructions:
            return ServiceResult.failure(
                "task_instructions can only be set on agent-based actions"
            )
        if for_agent or task_instructions is not None:
            if task_instructions is not None:
                action.task_instructions = task_instructions
            if pre_authorized_tools is not None:
                action.pre_authorized_tools = pre_authorized_tools

        # An action whose analyzer or agent became unavailable can still be
        # switched off. Switching it on again takes the check.
        if not action.disabled and not configuration_allowed(action):
            return ServiceResult.failure(cls.RESOURCE_UNAVAILABLE)
        action.save()
        return ServiceResult.success(action)

    @classmethod
    def for_deletion(cls, user: User, action_pk: Any) -> ServiceResult[CorpusAction]:
        """The action, for whoever may delete it. ``CHANGES`` in
        ``authorization/corpus_actions.py`` says who that is."""
        from opencontractserver.corpuses.models import CorpusAction

        action = cls.get_or_none(CorpusAction, action_pk, user, PermissionTypes.DELETE)
        if action is None:
            return ServiceResult.failure(cls._NOT_FOUND_MESSAGE)
        return ServiceResult.success(action)

    @classmethod
    def runs_by_hand(cls, user: User, action_pk: Any) -> bool:
        """Whether ``user`` may choose a document and run an action on it. That is for
        site administrators, and ``run_action`` asks for more."""
        from opencontractserver.corpuses.models import CorpusAction

        return administers(user, CorpusAction, PermissionTypes.UPDATE, pk=action_pk)

    @classmethod
    def run_action(
        cls, user: User, action_pk: Any, document_pk: Any
    ) -> ServiceResult[CorpusActionExecution]:
        """Queue an agent action for one document of its corpus, also if it ran before."""
        from opencontractserver.corpuses.models import (
            CorpusAction,
            CorpusActionExecution,
        )
        from opencontractserver.documents.models import Document
        from opencontractserver.tasks.agent_tasks import run_agent_corpus_action

        if not cls.runs_by_hand(user, action_pk):
            return ServiceResult.failure(cls._NOT_FOUND_MESSAGE)
        action = cls.get_or_none(CorpusAction, action_pk, user)
        if action is None or action.disabled or not start_or_refuse(user, action):
            return ServiceResult.failure(cls._NOT_FOUND_MESSAGE)
        if not action.is_agent_action:
            return ServiceResult.failure(
                "Only agent-based actions can be manually triggered."
            )
        document = cls.get_or_none(
            Document, document_pk, user, wanted_for=PermissionTypes.CREATE
        )
        if (
            document is None
            or not active_paths(action.corpus_id).filter(document=document).exists()
        ):
            return ServiceResult.failure("Document is not in this action's corpus.")

        execution = CorpusActionExecution.objects.create(
            corpus_action=action,
            document=document,
            corpus=action.corpus,
            action_type=CorpusActionExecution.ActionType.AGENT,
            status=CorpusActionExecution.Status.QUEUED,
            trigger=action.trigger,
            queued_at=timezone.now(),
            creator=user,
        )
        # A worker cannot see the execution before it is committed.
        transaction.on_commit(
            lambda: run_agent_corpus_action.delay(
                corpus_action_id=action.pk,
                document_id=document.pk,
                user_id=user.pk,
                execution_id=execution.pk,
                force=True,
            )
        )
        # The choices become plain strings, as in a row that was loaded.
        execution.refresh_from_db()
        return ServiceResult.success(execution)

    @classmethod
    def batch_run_on_corpus(
        cls,
        user: User,
        action_id: int,
    ) -> ServiceResult[BatchRunSummary]:
        """Queue an agent action against every eligible document in its corpus."""
        # Local imports keep this module importable when the corpuses app is
        # still loading (the model module is heavy and pulls in signals).
        from opencontractserver.corpuses.models import CorpusAction

        try:
            action = CorpusAction.objects.select_related("corpus").get(pk=action_id)
        except CorpusAction.DoesNotExist:
            return ServiceResult.failure(cls._NOT_FOUND_MESSAGE)

        return cls.batch_run_action(user, action)

    @classmethod
    def batch_run_action(
        cls,
        user: User,
        action: CorpusAction,
        *,
        allow_partial: bool = False,
    ) -> ServiceResult[BatchRunSummary]:
        """Check the caller for both direct and template-driven runs.

        With ``allow_partial=True``, an eligible set larger than
        ``BATCH_RUN_MAX_DOCS`` queues the first ``BATCH_RUN_MAX_DOCS``
        documents (deterministic id order) instead of refusing; the remainder
        is derivable from the summary as
        ``total_active_documents - skipped_already_run_count - queued_count``,
        and a repeat call continues where this one left off.
        """
        from opencontractserver.corpuses.models import (
            CorpusActionExecution,
            CorpusActionTrigger,
        )
        from opencontractserver.corpuses.services.corpus_documents import (
            CorpusDocumentService,
        )
        from opencontractserver.tasks.agent_tasks import run_agent_corpus_action

        if not start_or_refuse(user, action):
            return ServiceResult.failure(cls._NOT_FOUND_MESSAGE)
        corpus = action.corpus
        if not action.is_agent_action:
            return ServiceResult.failure(
                "Only agent-based corpus actions can be batch-run on every "
                "document. Fieldset and analyzer actions already have "
                "corpus-wide execution paths."
            )

        if action.disabled:
            return ServiceResult.failure(
                "This action is disabled. Re-enable it before batch-running."
            )

        # Atomic block narrows (does not eliminate) the double-queue race;
        # real fix is a partial unique index on (corpus_action, document) WHERE status IN ('queued','running').
        with transaction.atomic():
            active_doc_ids = set(
                CorpusDocumentService.get_corpus_documents_visible_to_user(
                    user, corpus
                ).values_list("id", flat=True)
            )
            total_active = len(active_doc_ids)
            already_run_ids = cls._already_run_document_ids(action)
            # sort eligible_ids so insertion order is deterministic
            # (tests + logs)
            eligible_ids = sorted(active_doc_ids - already_run_ids)
            skipped_count = len(active_doc_ids & already_run_ids)

            if not eligible_ids:
                cls.log_action(
                    "Batch-run skipped (no eligible docs) for",
                    action,
                    user,
                    total_active=total_active,
                    skipped_already_run=skipped_count,
                )
                return ServiceResult.success(
                    BatchRunSummary(
                        executions=[],
                        queued_count=0,
                        skipped_already_run_count=skipped_count,
                        total_active_documents=total_active,
                    )
                )

            if len(eligible_ids) > BATCH_RUN_MAX_DOCS:
                if not allow_partial:
                    return ServiceResult.failure(
                        f"The eligible set ({len(eligible_ids)} documents) "
                        f"exceeds the per-call cap of {BATCH_RUN_MAX_DOCS}. "
                        "Wait for in-flight runs to complete, or narrow the "
                        "corpus first."
                    )
                # Partial mode: queue the first cap-many (ids are sorted, so a
                # repeat call deterministically continues with the rest).
                eligible_ids = eligible_ids[:BATCH_RUN_MAX_DOCS]

            executions = CorpusActionExecution.bulk_queue(
                corpus_action=action,
                document_ids=eligible_ids,
                trigger=CorpusActionTrigger.MANUAL_BATCH.value,
                user_id=user.id,
            )

            action_pk = action.id
            user_pk = user.id
            for execution in executions:
                # ``functools.partial`` eagerly binds the arguments, so each
                # callback captures the row it was created for (a lambda
                # closing over the loop variable would leak the last
                # iteration's value into every scheduled call).
                transaction.on_commit(
                    partial(
                        run_agent_corpus_action.delay,
                        corpus_action_id=action_pk,
                        document_id=execution.document_id,
                        user_id=user_pk,
                        execution_id=execution.id,
                        force=True,
                    )
                )

        cls.log_action(
            "Batch-queued",
            action,
            user,
            queued=len(executions),
            skipped_already_run=skipped_count,
            total_active=total_active,
        )

        return ServiceResult.success(
            BatchRunSummary(
                executions=list(executions),
                queued_count=len(executions),
                skipped_already_run_count=skipped_count,
                total_active_documents=total_active,
            )
        )

    @classmethod
    def add_template(
        cls, user: User, corpus_pk: Any, template_pk: Any
    ) -> ServiceResult[CorpusAction]:
        """``install_template`` for the rows with these IDs. It takes CRUD on the corpus."""
        from opencontractserver.corpuses.models import Corpus, CorpusActionTemplate

        corpus = cls.get_or_none(Corpus, corpus_pk, user, PermissionTypes.CRUD)
        if corpus is None:
            return ServiceResult.failure(
                "You don't have permission to add templates to this corpus"
            )
        # Templates are part of the installation, for everybody.
        templates = CorpusActionTemplate.objects.filter(is_active=True)
        template = templates.filter(pk=template_pk).first()
        if template is None:
            return ServiceResult.failure("Template not found or inactive")
        action, created = cls.install_template(user, corpus, template)
        if action is None or not created:
            return ServiceResult.failure(
                "This template has already been added to the corpus"
            )
        return ServiceResult.success(action)

    @classmethod
    def install_template(
        cls,
        user: User,
        corpus: Corpus,
        template: CorpusActionTemplate,
    ) -> tuple[CorpusAction | None, bool]:
        """Clone ``template`` into ``corpus`` as a ``CorpusAction``, idempotently.

        The single home for the install recipe shared by ``AddTemplateToCorpus``
        and the intelligence-setup bundle: fast-path dedupe on
        ``source_template``, savepoint-wrapped clone so a duplicate-insert race
        cannot poison the outer transaction, ``IntegrityError`` recovery by
        re-query, and a CRUD grant on the new row to the installing user.

        The caller must have verified write permission on ``corpus`` (both
        callers gate at CRUD) and that ``template`` is active. Returns
        ``(action, created)`` — ``created=False`` with the existing row when
        the template was already installed (or lost a concurrent race).
        Non-``IntegrityError`` clone failures propagate to the caller.
        """
        from opencontractserver.corpuses.models import CorpusAction

        existing = CorpusAction.objects.filter(
            corpus=corpus, source_template=template
        ).first()
        if existing is not None:
            return existing, False

        try:
            with transaction.atomic():
                action = template.clone_to_corpus(corpus, creator=user)
        except IntegrityError:
            # A concurrent installer won the unique-insert race; re-fetch the row
            # it created. ``.first()`` can theoretically still return ``None`` if
            # that racing transaction rolled back in the sliver between its insert
            # and this re-query — practically impossible, but the return type stays
            # ``CorpusAction | None`` and callers (``intelligence_setup.setup``)
            # skip on ``action is None`` rather than assume a row exists.
            return (
                CorpusAction.objects.filter(
                    corpus=corpus, source_template=template
                ).first(),
                False,
            )

        set_permissions_for_obj_to_user(user, action, [PermissionTypes.CRUD])
        return action, True

    @classmethod
    def _already_run_document_ids(cls, action: CorpusAction) -> set[int]:
        """Document IDs with a QUEUED, RUNNING, or COMPLETED execution for ``action``."""
        from opencontractserver.corpuses.models import CorpusActionExecution

        return set(
            CorpusActionExecution.objects.filter(
                corpus_action_id=action.id,
                status__in=[
                    CorpusActionExecution.Status.QUEUED,
                    CorpusActionExecution.Status.RUNNING,
                    CorpusActionExecution.Status.COMPLETED,
                ],
                document_id__isnull=False,
            )
            .values_list("document_id", flat=True)
            .distinct()
        )


def _changes(user: Any, action: CorpusAction) -> bool:
    change = PermissionTypes.UPDATE
    return (
        CorpusActionService.user_has(action.corpus, user, change)
        and owns(user, action, change)
        and (not action.run_on_all_corpuses or administers(user, action, change))
    )


also_decides(
    "corpuses.CorpusAction",
    "change it",
    "corpuses/services/corpus_actions.py::update_action",
    _changes,
)

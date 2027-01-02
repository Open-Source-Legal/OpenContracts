"""Analysis lifecycle service — analysis CRUD beyond the read-only optimizer.

The Phase-3 :class:`opencontractserver.analyzer.services.analysis_service.AnalysisService`
covers read-side visibility (``get_visible_analyses``, ``check_analysis_permission``,
``get_analysis_annotations``). :class:`AnalysisLifecycleService` covers the
*write* surface — starting an analysis, making it public, and deleting it —
that used to live inline in ``config/graphql/analysis_mutations.py``.

Phase 5 of the service-layer centralization roadmap — see
``docs/refactor_plans/2026-05-19-service-layer-centralization-design.md``.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from django.db import transaction
from django.utils import timezone

from opencontractserver.analyzer.services.run_input import vetted_run_input
from opencontractserver.constants.document_processing import (
    MAX_PROCESSING_ERROR_LENGTH,
)
from opencontractserver.shared.services.authorization import (
    one_of,
    refused,
    went_without,
)
from opencontractserver.shared.services.authorization.corpus_actions import (
    applies_to,
    can_manage,
    can_use_resource,
    configuration_allowed,
)
from opencontractserver.shared.services.authorization.corpuses import (
    documents_in_corpus,
)
from opencontractserver.shared.services.authorization.ethical_walls import walled
from opencontractserver.shared.services.authorization.other_rules import also_decides
from opencontractserver.shared.services.authorization.roles import (
    administers,
    site_admin,
)
from opencontractserver.shared.services.authorization.standard import (
    is_locked_by_other,
)
from opencontractserver.shared.services.base import BaseService
from opencontractserver.shared.services.conventions import ServiceResult
from opencontractserver.shared.user_can_mixin import is_deactivated
from opencontractserver.types.enums import JobStatus, PermissionTypes
from opencontractserver.utils.text import truncate

if TYPE_CHECKING:
    from opencontractserver.analyzer.models import Analysis
    from opencontractserver.corpuses.models import Corpus, CorpusAction
    from opencontractserver.shared.services.authorization.corpus_actions import (
        RunScope,
    )

logger = logging.getLogger(__name__)


class AnalysisLifecycleService(BaseService):
    """Analysis lifecycle operations — start, make public, delete.

    Reads are owned by :class:`AnalysisService` (Phase 3); this service owns
    the mutating surface. The jobs it queues ask it again when they start, because
    rights can go while a job waits.
    """

    # Statuses that count as "this analysis still has pending/in-flight work",
    # used by ``active_analysis_exists`` as the duplicate-job guard.
    _ACTIVE_ANALYSIS_STATUSES = (
        JobStatus.CREATED.value,
        JobStatus.QUEUED.value,
        JobStatus.RUNNING.value,
    )

    @classmethod
    def active_analysis_exists(
        cls,
        corpus_pk: Any,
        analyzer_task_name: str,
    ) -> bool:
        """Return True when ``corpus_pk`` already has a queued/running analysis
        for the given analyzer ``task_name``.

        The duplicate-job guard for the enrichment / crawl runner. Callers that
        must make this an atomic check-and-create (no TOCTOU) should hold the
        corpus dispatch lock — see :meth:`lock_corpus_for_dispatch`.
        """
        from opencontractserver.analyzer.models import Analysis

        return Analysis.objects.filter(
            analyzed_corpus_id=corpus_pk,
            analyzer__task_name=analyzer_task_name,
            status__in=cls._ACTIVE_ANALYSIS_STATUSES,
        ).exists()

    @classmethod
    def lock_corpus_for_dispatch(cls, corpus_pk: Any) -> None:
        """Take a row-level lock on the corpus to serialize analysis dispatch.

        MUST be called inside a ``transaction.atomic()`` block; the
        ``select_for_update`` lock is held until that transaction commits. With
        the lock held, a caller can run :meth:`active_analysis_exists` and then
        create the analysis as one atomic check-and-create, so two concurrent
        dispatch requests for the same corpus cannot both pass the
        duplicate-job guard and double-dispatch (TOCTOU).

        A missing corpus row is a no-op (nothing to lock); the caller's
        downstream visibility check rejects the unknown pk.
        """
        from opencontractserver.corpuses.models import Corpus

        # Evaluating the queryset (``.first()``) is what acquires the lock.
        Corpus.objects.select_for_update().filter(pk=corpus_pk).first()

    PUBLISHED_BY_ADMINISTRATORS = "Only superusers can make analyses public."

    # The unified IDOR-safe message used by ``delete_analysis``. Surfacing the
    # same string whether the analysis doesn't exist, the caller can't see
    # it, or they can see it but lack DELETE blocks enumeration of analysis
    # pks (Phase D IDOR pattern).
    _RUN_REFUSED_MSG = "Whoever started this analysis may not run it any more."
    DOCUMENTS_REFUSED = (
        "Not in the corpus any more, or not open to whoever started this analysis."
    )
    _DELETE_NOT_FOUND_MSG = (
        "Analysis not found or you don't have permission to delete it."
    )

    @staticmethod
    def may_publish(user: Any, analysis_pk: Any) -> bool:
        """Whether ``user`` is somebody who makes analyses public, a superuser.

        ``publishable`` asks about the analysis itself.
        """
        from opencontractserver.analyzer.models import Analysis

        return administers(user, Analysis, PermissionTypes.PERMISSION, pk=analysis_pk)

    @classmethod
    def publishable(cls, user: Any, analysis_pk: Any) -> ServiceResult[Analysis]:
        """The analysis, if ``user`` may make it public. **Superusers only.**

        They also need READ on it, and a wall stops them like anyone else. Asked
        when the request comes in, and again when the job runs.
        """
        from opencontractserver.analyzer.models import Analysis

        publish = PermissionTypes.PERMISSION
        if not cls.may_publish(user, analysis_pk):
            return ServiceResult.failure(cls.PUBLISHED_BY_ADMINISTRATORS)
        analysis = cls.get_or_none(Analysis, analysis_pk, user)
        if analysis is None or walled(user, analysis, publish):
            if analysis is not None:
                refused(user, analysis, publish)
            return ServiceResult.failure(
                "Analysis not found or you don't have permission to publish it."
            )
        return ServiceResult.success(analysis)

    @classmethod
    def make_public(
        cls,
        user: Any,
        analysis_pk: Any,
    ) -> ServiceResult[str]:
        """Kick off the make-public task for an analysis (see ``publishable``).

        Returns ``ServiceResult.success`` with the user-facing status
        message once the Celery task is dispatched.
        """
        from opencontractserver.tasks.permissioning_tasks import (
            make_analysis_public_task,
        )

        analysis, error = cls.publishable(user, analysis_pk)
        if analysis is None:
            return ServiceResult.failure(error)

        cls.log_action("Dispatching make-public for", analysis, user)
        make_analysis_public_task.si(
            analysis_id=analysis.pk, publisher_id=user.pk
        ).apply_async()
        return ServiceResult.success(
            "Starting an OpenContracts worker to make your analysis public! "
            "Underlying corpus must be made public too!"
        )

    @classmethod
    def runnable_corpus(cls, user: Any, corpus_pk: Any) -> Corpus | None:
        """The corpus, if ``user`` may run an analyzer on it. ``None`` otherwise.

        That takes UPDATE, because a run writes into the corpus. **Superusers may run
        one on any corpus they can READ** (the retained admin runner privilege, see
        docs/permissioning/consolidated_permissioning_guide.md), unless a legal hold
        stops the change. Ask before saying anything about the runs of a corpus.
        """
        from opencontractserver.corpuses.models import Corpus

        update = PermissionTypes.UPDATE
        corpus = one_of(cls.filter_visible(Corpus, user), corpus_pk, user, update)
        if corpus is None or cls._runs_as_admin(user, corpus):
            return corpus
        return None if cls.require_permission(corpus, user, update) else corpus

    @staticmethod
    def _runs_as_admin(user: Any, corpus: Corpus) -> bool:
        """For somebody who can read ``corpus``. A legal hold binds administrators too."""
        return site_admin(user) and not walled(user, corpus, PermissionTypes.UPDATE)

    @classmethod
    def start_document_analysis(
        cls,
        user: Any,
        *,
        analyzer_pk: Any,
        document_pk: Any | None = None,
        corpus_pk: Any | None = None,
        document_pks: Iterable[Any] | None = None,
        analysis_input_data: dict[str, Any] | None = None,
        corpus_action: CorpusAction | None = None,
        run_scope: RunScope | None = None,
    ) -> ServiceResult[Analysis]:
        """Start a document or corpus analysis using the specified analyzer.

        A run writes annotations, and for some analyzers references and labels,
        into the corpus it is given: see ``runnable_corpus``. A document on
        its own needs READ: those results are private to the analysis, see
        ``doc_analyzer_task``. A document given with a corpus must be in it.

        A run on a corpus takes everything in it. ``document_pks`` are for a caller that
        has looked up what ``user`` can read there, and wants the run to keep to that.
        ``corpus_action`` is the one that it is a part of, and ``run_scope`` the limits of
        an agent that works without a person.

        The analyzer must be one the caller can READ, and not be disabled. Its
        input goes through ``vetted_run_input``.

        Every failed check returns the same message, whether or not the target
        exists.

        At least one of ``document_pk`` or ``corpus_pk`` MUST be provided —
        ``process_analyzer`` itself enforces this, but the service surfaces
        a clear failure so the caller doesn't reach the worker layer with a
        malformed payload.
        """
        from opencontractserver.analyzer.models import Analyzer
        from opencontractserver.documents.models import Document
        from opencontractserver.tasks.corpus_tasks import process_analyzer

        if corpus_pk is None and (document_pk is None or document_pks is not None):
            return ServiceResult.failure(
                "One of document_pk and corpus_pk must be provided"
            )

        not_found_msg = "Resource not found or you do not have permission."

        if document_pk is not None:
            readable = cls.filter_visible(Document, user)
            if one_of(readable, document_pk, user, PermissionTypes.READ) is None:
                return ServiceResult.failure(not_found_msg)

        # ``None`` is everything in the corpus. So is an empty list for the task.
        chosen = None if document_pks is None else {int(pk) for pk in document_pks}
        if document_pk is not None:
            chosen = {int(document_pk)}
        if chosen is not None and not chosen:
            return ServiceResult.failure("There are no documents to run on.")

        if corpus_pk is not None:
            corpus_obj = cls.runnable_corpus(user, corpus_pk)
            if corpus_obj is None:
                return ServiceResult.failure(not_found_msg)
            there = documents_in_corpus(Document.objects.all(), user, corpus_obj.pk)
            if chosen and there.filter(pk__in=chosen).count() != len(chosen):
                return ServiceResult.failure(not_found_msg)

        analyzer = Analyzer.objects.filter(pk=analyzer_pk).first()
        if analyzer is None or not can_use_resource(user, analyzer, corpus_pk):
            went_without(user, Analyzer, [analyzer_pk])
            return ServiceResult.failure(not_found_msg)
        try:
            run_input = vetted_run_input(user, analyzer, analysis_input_data, run_scope)
        except ValueError as denied:
            return ServiceResult.failure(str(denied))

        # ``process_analyzer`` queues the run once this is committed.
        with transaction.atomic():
            analysis = process_analyzer(
                user_id=user.id,
                analyzer=analyzer,
                corpus_id=corpus_pk,
                document_ids=None if chosen is None else sorted(chosen),
                corpus_action=corpus_action,
                analysis_input_data=run_input,
            )
        if analysis is None:
            return ServiceResult.failure("Analyzer could not be started.")
        cls.log_action("Started", analysis, user)
        return ServiceResult.success(analysis)

    @classmethod
    def still_allowed(
        cls, analysis: Analysis, options: dict[str, Any] | None = None
    ) -> bool:
        """Whether whoever started ``analysis`` could start it now.

        A run can wait in a queue for long, so each of its jobs asks again. A run that
        an event of a corpus started rests on the person who installed the action, and
        the one who caused the event has to read the corpus. Any other takes what
        ``start_document_analysis`` takes. ``options`` is the input of the run, if it
        may hold something that takes a right of its own.
        """
        from opencontractserver.corpuses.models import Corpus

        user, corpus = analysis.creator, analysis.analyzed_corpus
        action, analyzer = analysis.corpus_action, analysis.analyzer
        if is_deactivated(user):
            return False
        try:
            vetted_run_input(user, analyzer, options)
        except ValueError:
            return False
        if corpus is None:
            return can_use_resource(user, analyzer, None)
        if not cls.is_readable(Corpus, corpus.pk, user):
            return False
        if action is not None and (
            action.disabled or not applies_to(action, corpus.pk)
        ):
            return False
        # An agent chooses the analyzer itself. Any other action names it.
        if action is not None and not action.is_agent_action:
            return (
                action.analyzer_id == analyzer.pk
                and cls._installer_may_change(action, corpus)
                and configuration_allowed(action)
            )
        return can_use_resource(user, analyzer, corpus.pk) and cls._may_change(
            user, corpus
        )

    @staticmethod
    def documents_of_corpus(analysis: Analysis) -> list[Any]:
        """What a run on a whole corpus starts from, before ``documents_to_run``."""
        assert analysis.analyzed_corpus is not None
        rows = analysis.analyzed_corpus._get_active_documents()
        return list(rows.values_list("id", flat=True))

    @classmethod
    def documents_to_run(
        cls, analysis: Analysis, document_ids: list[Any], *, replaced: bool = False
    ) -> list[Any]:
        """Those of ``document_ids`` that ``analysis`` may go on with.

        In a corpus that is what the corpus holds now, as far as whoever started the
        run can read it there. By itself a document takes READ of its own, and so does
        an earlier version in the corpus, with ``replaced``. The run leaves out the
        others and says so.
        """
        still_open = cls._still_open(analysis, document_ids, replaced)
        left = [pk for pk in document_ids if int(pk) in still_open]
        lost = [int(pk) for pk in document_ids if int(pk) not in still_open]
        if lost:
            cls._skip_documents(analysis, lost)
        return left

    @classmethod
    def _still_open(
        cls, analysis: Analysis, document_ids: list[Any], replaced: bool
    ) -> set[int]:
        from opencontractserver.documents.models import Document

        corpus_id = analysis.analyzed_corpus_id
        if corpus_id is None:
            readable = cls.filter_visible(Document, analysis.creator)
        else:
            readable = documents_in_corpus(
                Document.objects.all(),
                analysis.creator,
                corpus_id,
                include_history=replaced,
            )
        found = readable.filter(pk__in=document_ids)
        return set(found.values_list("pk", flat=True))

    @classmethod
    def document_refusal(cls, analysis: Analysis, document_id: Any) -> str:
        """Why the job for this document may not start any more, or ``""``.

        The other documents of the run have jobs of their own.
        """
        if not cls.still_allowed(analysis):
            return cls.refuse_run(analysis)
        if cls.documents_to_run(analysis, [document_id]):
            return ""
        cls.record_outcome(analysis, cls.DOCUMENTS_REFUSED, passed=False)
        return cls.DOCUMENTS_REFUSED

    @classmethod
    def refuse_results(
        cls, analysis_id: Any, *, storing: bool = False
    ) -> Analysis | None:
        """The analysis, if what an external analyzer reports may not be stored any more.

        The analyzer can take long. Meanwhile whoever started the run may have lost the
        corpus, or a legal hold may stop every change of it. The run has failed then. The
        analyzer can report again when the rights are back, so the run keeps its documents.

        When it comes to ``storing`` them, documents that the person cannot read any more
        leave ``analyzed_documents``, and the import keeps to those that are left. One
        that has been replaced meanwhile stays: the results are about it.
        """
        from opencontractserver.analyzer.models import Analysis

        analysis = Analysis.objects.get(pk=analysis_id)
        submitted = list(analysis.analyzed_documents.values_list("pk", flat=True))
        reason = ""
        if not cls._may_store_results(analysis):
            reason = cls._RUN_REFUSED_MSG
        elif submitted and not cls._still_open(analysis, submitted, True):
            reason = cls.DOCUMENTS_REFUSED
        if reason:
            cls.refuse_run(analysis, reason)
        elif storing:
            cls.documents_to_run(analysis, submitted, replaced=True)
        return analysis if reason else None

    @classmethod
    def _may_store_results(cls, analysis: Analysis) -> bool:
        """``still_allowed`` for a run that is over. It asks about rights alone: switching
        off the action or the analyzer stops the next run, and not what this one found.
        """
        from opencontractserver.corpuses.models import Corpus

        user, corpus = analysis.creator, analysis.analyzed_corpus
        action = analysis.corpus_action
        if is_deactivated(user):
            return False
        if corpus is None:  # The results are private to the run.
            return True
        if not cls.is_readable(Corpus, corpus.pk, user):
            return False
        if action is None or action.is_agent_action:
            return cls._may_change(user, corpus)
        installer = action.creator
        return (
            can_manage(installer, action.corpus)
            and (site_admin(installer) or not action.run_on_all_corpuses)
            and cls._installer_may_change(action, corpus)
        )

    @classmethod
    def _may_change(cls, user: Any, corpus: Corpus) -> bool:
        return cls._runs_as_admin(user, corpus) or cls.user_has(
            corpus, user, PermissionTypes.UPDATE
        )

    @staticmethod
    def _installer_may_change(action: Any, corpus: Corpus) -> bool:
        """An action for all corpuses writes into ones that its installer has no right to,
        but not past a legal hold on them."""
        return not walled(action.creator, corpus, PermissionTypes.UPDATE)

    @classmethod
    def _skip_documents(cls, analysis: Analysis, document_ids: list[int]) -> None:
        """Tell the owner of the run which documents it leaves out."""
        from opencontractserver.analyzer.models import Analysis
        from opencontractserver.corpuses.models import CorpusActionExecution

        analysis.analyzed_documents.remove(*document_ids)
        listed = ", ".join(str(pk) for pk in document_ids)
        message = f"Skipped documents {listed}: {cls.DOCUMENTS_REFUSED}"
        with transaction.atomic():  # The jobs of other documents write there as well.
            row = Analysis.objects.select_for_update().get(pk=analysis.pk)
            row.import_log = "\n".join(filter(None, [row.import_log, message]))
            row.save(update_fields=["import_log", "modified"])
        for execution in CorpusActionExecution.objects.filter(
            analysis=analysis,
            document__in=document_ids,
            status=CorpusActionExecution.Status.RUNNING,
        ):
            execution.mark_skipped(reason=cls.DOCUMENTS_REFUSED)

    @staticmethod
    def end_executions(
        analysis: Analysis | int,
        error_message: str = "",
        *,
        reported: bool = False,
    ) -> int:
        """Those of the corpus action that started ``analysis`` end with it.

        With ``reported``, an external analyzer has. That also settles the ones that
        failed when earlier results were refused. Skipped documents stay skipped.
        """
        from opencontractserver.corpuses.models import CorpusActionExecution

        status = CorpusActionExecution.Status
        now = timezone.now()
        unsettled = [status.RUNNING, status.FAILED] if reported else [status.RUNNING]
        return CorpusActionExecution.objects.filter(
            analysis=analysis, status__in=unsettled
        ).update(
            status=status.FAILED if error_message else status.COMPLETED,
            error_message=truncate(error_message, MAX_PROCESSING_ERROR_LENGTH),
            completed_at=now,
            modified=now,
        )

    @classmethod
    def refuse_run(cls, analysis: Analysis, reason: str = "") -> str:
        """End a run that is not allowed any more. Returns what its owner is told."""
        reason = reason or cls._RUN_REFUSED_MSG
        analysis.status = JobStatus.FAILED.value
        analysis.analysis_completed = timezone.now()
        analysis.error_message = reason
        analysis.save(
            update_fields=["status", "analysis_completed", "error_message", "modified"]
        )
        logger.warning(
            "Analysis %s of user %s is refused: %s",
            analysis.pk,
            analysis.creator_id,
            reason,
        )
        cls.end_executions(analysis, reason)
        return reason

    @classmethod
    def record_outcome(cls, analysis: Analysis, message: str, *, passed: bool) -> None:
        """Store the message of one document's job, unless the run was refused.

        The jobs of the other documents write to the same row, and each has a copy of
        it from before. A job that passed does not hide that another one failed.
        """
        field = "result_message" if passed else "error_message"
        type(analysis)._base_manager.filter(pk=analysis.pk).exclude(
            status=JobStatus.FAILED.value
        ).update(modified=timezone.now(), **{field: message})

    @classmethod
    def deletable(cls, user: Any, analysis_pk: Any) -> ServiceResult[Analysis]:
        """The analysis, if ``user`` may delete it. Asked again when the job runs.

        Performs four gates in order:

        1. IDOR-safe lookup (``cls.get_or_none``) — same response for
           not-found and not-permitted.
        2. ``user_lock`` check — the lock is observable state to anyone who
           can READ the analysis, so a distinct error is OK here. Backend
           locks (``user_lock`` set by another user) reject; the lock-holder
           may proceed (so users can abandon hung analyses).
        3. DELETE permission — checked via the Tier-0 manager so the lookup
           and the gate stay in agreement.
        4. Its results — a legal hold on a document keeps what is on it
           (``require_deletable``).
        """
        from opencontractserver.analyzer.models import Analysis

        analysis = cls.get_or_none(Analysis, analysis_pk, user)
        if analysis is None:
            return ServiceResult.failure(cls._DELETE_NOT_FOUND_MSG)

        if is_locked_by_other(user, analysis):
            return ServiceResult.failure(
                "Specified object is locked by another user. Cannot be deleted."
            )

        if cls.require_permission(analysis, user, PermissionTypes.DELETE):
            return ServiceResult.failure(cls._DELETE_NOT_FOUND_MSG)

        if kept := cls.require_deletable(analysis, user):
            return ServiceResult.failure(kept)
        return ServiceResult.success(analysis)

    @classmethod
    def delete_analysis(
        cls,
        user: Any,
        analysis_pk: Any,
    ) -> ServiceResult[None]:
        """Delete an analysis (see ``deletable``), asynchronously.

        Dispatches ``delete_analysis_and_annotations_task`` and returns
        ``ServiceResult.success(None)``.
        """
        from opencontractserver.tasks import delete_analysis_and_annotations_task

        analysis, error = cls.deletable(user, analysis_pk)
        if analysis is None:
            return ServiceResult.failure(error)

        delete_analysis_and_annotations_task.si(
            analysis_pk=analysis_pk, user_id=user.pk
        ).apply_async()
        cls.log_action("Dispatched delete for", analysis, user)
        return ServiceResult.success(None)


also_decides(
    "corpuses.Corpus",
    "run an analyzer on it",
    "analyzer/services/analysis_lifecycle_service.py::runnable_corpus",
    lambda user, corpus: AnalysisLifecycleService.runnable_corpus(user, corpus.pk),
)
also_decides(
    "analyzer.Analysis",
    "make it public",
    "analyzer/services/analysis_lifecycle_service.py::publishable",
    lambda user, analysis: AnalysisLifecycleService.publishable(user, analysis.pk).ok,
)
also_decides(
    "analyzer.Analysis",
    "delete it with its results",
    "analyzer/services/analysis_lifecycle_service.py::deletable",
    lambda user, analysis: AnalysisLifecycleService.deletable(user, analysis.pk).ok,
)

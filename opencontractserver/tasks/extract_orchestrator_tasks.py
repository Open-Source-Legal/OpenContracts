import inspect
import logging
from functools import lru_cache
from typing import Callable, Optional

from celery import chord, group, shared_task
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from opencontractserver.constants.extracts import EXTRACT_TASK_MODULE
from opencontractserver.documents.models import DocumentAnalysisRow
from opencontractserver.extracts.models import Datacell, Extract, Fieldset
from opencontractserver.extracts.services import ExtractService
from opencontractserver.notifications.models import (
    Notification,
    NotificationTypeChoices,
)
from opencontractserver.notifications.signals import (
    broadcast_notification_via_websocket,
)
from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization.sources import (
    extract_details,
)
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.celery_tasks import get_extract_task_by_name
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

logger = logging.getLogger(__name__)


@lru_cache(maxsize=64)
def _task_accepts_kwarg(task_func, kwarg_name: str) -> bool:
    """Return True if ``task_func.run`` declares ``kwarg_name`` (or **kwargs).

    Cached so we only inspect once per (task, kwarg) pair across the worker.
    """
    target = getattr(task_func, "run", task_func)
    try:
        sig = inspect.signature(target)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.name == kwarg_name:
            return True
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
    return False


def task_for_cell(cell: Datacell) -> Optional[Callable]:
    """The task that fills ``cell``. Without one the cell fails and says why."""
    task_name = cell.column.task_name
    task = get_extract_task_by_name(task_name)
    if task is None:
        logger.error(f"Task {task_name} not found for column {cell.column_id}")
        cell.failed = timezone.now()
        cell.stacktrace = (
            f"Task {task_name} is not a registered extract task. "
            f"Extract tasks are defined in {EXTRACT_TASK_MODULE}."
        )
        cell.save(update_fields=["failed", "stacktrace", "modified"])
    return task


@shared_task
def mark_extract_complete(extract_id):
    """Mark extract as complete and update any related CorpusActionExecutions."""
    from opencontractserver.corpuses.models import CorpusActionExecution

    extract = Extract.objects.get(pk=extract_id)
    extract.finished = timezone.now()
    extract.save()

    # Mark any related CorpusActionExecutions as completed
    # These were set to RUNNING when the extract tasks were queued
    updated_count = CorpusActionExecution.objects.filter(
        extract_id=extract_id, status=CorpusActionExecution.Status.RUNNING
    ).update(status=CorpusActionExecution.Status.COMPLETED, completed_at=timezone.now())

    if updated_count:
        logger.info(
            f"Extract {extract_id} marked complete, "
            f"updated {updated_count} CorpusActionExecution(s)"
        )
    else:
        logger.info(f"Extract {extract_id} marked complete")

    # Create extract completion notification (Issue #624)
    try:
        if extract.creator:
            # Someone else who may edit the extract can choose its schema.
            fieldset = BaseService.get_or_none(
                Fieldset, extract.fieldset_id, extract.creator
            )
            notification = Notification.objects.create(
                recipient=extract.creator,
                notification_type=NotificationTypeChoices.EXTRACT_COMPLETE,
                data={
                    "extract_id": extract.id,
                    "extract_name": extract.name,
                    "document_count": extract.documents.count(),
                    "fieldset_name": fieldset.name if fieldset else None,
                },
            )
            broadcast_notification_via_websocket(notification)
            logger.debug(
                f"Created EXTRACT_COMPLETE notification for {extract.creator.username}"
            )
    except Exception as e:
        logger.warning(f"Failed to create extract completion notification: {e}")


def dispatch_extract_cells(extract_id: int | str, tasks: list) -> None:
    """Run an extract's cell tasks, then mark it complete however they end.

    Celery skips a chord's body when any header task fails and calls the
    body's ``link_error`` callbacks instead. Linking ``mark_extract_complete``
    there means a cell task that raises (an invalid column, a crash before the
    cell settles, a custom column task) cannot leave the extract running
    forever. It runs once, after every header task has returned.
    """
    from celery import current_app

    if not tasks:
        logger.warning(f"No extraction tasks to run for extract {extract_id}")
        mark_extract_complete(extract_id)
        return
    if current_app.conf.task_always_eager:
        # Chords do not run under eager mode, so execute the cells in turn.
        logger.info(f"EAGER MODE: Running {len(tasks)} extraction tasks synchronously")
        for i, task in enumerate(tasks, 1):
            try:
                task.apply()
            except Exception as e:
                logger.error(f"    Task {i} failed with error: {e}", exc_info=True)
        mark_extract_complete(extract_id)
        return
    complete = mark_extract_complete.si(extract_id)
    chord(group(*tasks))(complete.on_error(mark_extract_complete.si(extract_id)))
    logger.info(f"Queued {len(tasks)} extraction tasks for extract {extract_id}")


@shared_task
def run_extract(extract_id: Optional[str | int], user_id: str | int):
    logger.info(f"Run extract for extract {extract_id}")

    if extract_id is None:
        logger.error("run_extract called without an extract_id — aborting")
        return

    logger.info(f"Fetching extract with ID: {extract_id}")
    extract = Extract.objects.get(pk=extract_id)
    logger.info(f"Found extract: {extract.name} (ID: {extract.id})")

    # Re-validate permissions at task execution time (defense-in-depth).
    User = get_user_model()
    try:
        requesting_user = User.objects.get(pk=user_id, is_active=True)
    except User.DoesNotExist:
        logger.error(f"User {user_id} not found — aborting extract {extract_id}")
        return

    if (
        BaseService.require_permission(extract, requesting_user, PermissionTypes.UPDATE)
        or not extract_details(requesting_user)
        .filter(
            pk=extract.pk,
            fieldset__in=BaseService.filter_visible(Fieldset, requesting_user),
        )
        .exists()
    ):
        logger.error(
            f"User {user_id} lacks permission for extract {extract_id} — aborting"
        )
        return

    logger.info(f"Setting started timestamp for extract {extract.id}")
    with transaction.atomic():
        extract.started = timezone.now()
        extract.save()
        logger.info(f"Extract {extract.id} marked as started at {extract.started}")

    fieldset = extract.fieldset
    logger.info(f"Using fieldset: {fieldset.name} (ID: {fieldset.id})")

    logger.info(f"Retrieving document IDs for extract {extract.id}")
    document_ids = ExtractService.filter_documents_in_scope(
        requesting_user, extract.corpus, extract.documents.all()
    ).values_list("id", flat=True)
    logger.info(f"Found {len(document_ids)} documents to process: {list(document_ids)}")

    # Pull the iteration's captured model from extract.model_config so it can
    # be forwarded to each column task as ``model_override``. ``None`` means
    # "use the column/system default", preserving prior behaviour.
    model_config = extract.model_config or {}
    extract_model_override = model_config.get("model") or None

    tasks = []
    logger.info(f"Beginning document processing loop for extract {extract.id}")

    for document_id in document_ids:
        logger.info(f"Processing document ID: {document_id} for extract {extract.id}")

        row_results = DocumentAnalysisRow(
            document_id=document_id, extract_id=extract_id, creator=extract.creator
        )
        row_results.save()

        for column in fieldset.columns.all():

            with transaction.atomic():
                cell = Datacell.objects.create(
                    extract=extract,
                    column=column,
                    data_definition=column.output_type,
                    creator_id=user_id,
                    document_id=document_id,
                )

                set_permissions_for_obj_to_user(user_id, cell, [PermissionTypes.CRUD])

                # Add data cell to tracking
                row_results.data.add(cell)

                task_func = task_for_cell(cell)
                if task_func is None:
                    continue

                logger.info(
                    f"  Created datacell {cell.pk} for column '{column.name}' with task '{column.task_name}'"
                )

                # Add the task to the group. When the iteration captured a
                # specific model in ``extract.model_config``, forward it via
                # the ``model_override`` kwarg the column task already
                # accepts (introduced for the benchmark runner). Only the
                # canonical ``doc_extract_query_task`` accepts this kwarg
                # today, so we gate on the actual task signature to avoid
                # breaking custom column tasks.
                task_kwargs: dict = {}
                if extract_model_override and _task_accepts_kwarg(
                    task_func, "model_override"
                ):
                    task_kwargs["model_override"] = extract_model_override

                tasks.append(task_func.si(cell.pk, **task_kwargs))  # type: ignore[attr-defined]

    dispatch_extract_cells(extract_id, tasks)

    logger.info(f"Extract processing initiated for extract {extract.id}")

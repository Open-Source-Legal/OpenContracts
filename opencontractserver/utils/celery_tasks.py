from functools import wraps
from typing import Callable, Optional

from config.celery_app import app as celery_app
from opencontractserver.constants.extracts import EXTRACT_TASK_MODULE


def raise_on_error_result(func):
    """Let pipeline callers turn returned task errors into chain failures.

    Keep the user/document task signature so Celery still rejects malformed
    calls before dispatch. Standalone calls retain their result dictionaries.
    Exceptions (including
    Celery retry/replacement control flow) pass through without interception.
    """

    @wraps(func)
    def run(self, user_id, doc_id, *, raise_on_error=False):
        result = func(self, user_id, doc_id)
        if raise_on_error and "error" in result:
            raise RuntimeError(result.get("error") or "Document processing failed")
        return result

    return run


def get_task_by_name(task_name) -> Optional[Callable]:
    """
    Try to get celery task function Callable by name
    """
    try:
        return celery_app.tasks.get(task_name)
    except Exception:
        return None


def get_extract_task_by_name(task_name) -> Optional[Callable]:
    """
    Get celery task function Callable by name, only for the tasks that fill a
    datacell. Other tasks would read the datacell id as something else's id.
    """
    if str(task_name).rpartition(".")[0] != EXTRACT_TASK_MODULE:
        return None
    return get_task_by_name(task_name)


def get_doc_analyzer_task_by_name(task_name) -> Optional[Callable]:
    """
    Get celery task function Callable by name, only for tasks decorated with doc_analyzer_task
    """
    try:
        task = celery_app.tasks.get(task_name)
        if task and getattr(task, "is_doc_analyzer_task", False):
            return task
        return None
    except Exception:
        return None


def get_corpus_analyzer_task_by_name(task_name) -> Optional[Callable]:
    """
    Get celery task function Callable by name, only for tasks decorated with corpus_analyzer_task
    """
    try:
        task = celery_app.tasks.get(task_name)
        if task and getattr(task, "is_corpus_analyzer_task", False):
            return task
        return None
    except Exception:
        return None


def get_analyzer_task_by_name(task_name) -> Optional[Callable]:
    """
    Get celery task function Callable by name for either analyzer flavour
    (doc-scoped or corpus-scoped). Used by registration sync and system
    checks, which treat both identically; dispatch distinguishes them.
    """
    return get_doc_analyzer_task_by_name(task_name) or get_corpus_analyzer_task_by_name(
        task_name
    )

"""Keys that let a program upload, for the audit trail: who may, and from when to when.

Whichever way they change: through the services, in the admin or in a script. Only a bare
``QuerySet.update`` leaves no entry.
"""

from typing import Any

from django.conf import settings
from django.db.models.signals import post_delete, post_save, pre_delete, pre_save
from django.dispatch import receiver

from opencontractserver.shared.access_events import record_credential
from opencontractserver.worker_uploads.models import CorpusAccessToken, WorkerAccount

_WATCHED = {
    WorkerAccount: ("is_active", "user_id"),
    CorpusAccessToken: (
        "is_active",
        "expires_at",
        "can_push_authority_sections",
        "corpus_id",
        "worker_account_id",
    ),
}


def _state(row: Any) -> dict[str, Any]:
    """Of a row as it was loaded, ready for ``detail``."""
    state = {field: getattr(row, field) for field in _WATCHED[type(row)]}
    if state.get("expires_at"):
        state["expires_at"] = state["expires_at"].isoformat()
    return state


def _record(row: Any, event: str, **detail: Any) -> None:
    if isinstance(row, CorpusAccessToken):
        holder, detail["corpus_id"] = row.worker_account.user, row.corpus_id
    else:
        holder = row.user
    record_credential(row, holder, event=event, **detail)


@receiver(pre_save, sender=WorkerAccount)
@receiver(pre_save, sender=CorpusAccessToken)
def remember_state(sender: Any, instance: Any, raw: bool, **kwargs: Any) -> None:
    if not raw:
        before = sender._base_manager.filter(pk=instance.pk).first()
        instance._state_before = None if before is None else _state(before)


@receiver(post_save, sender=WorkerAccount)
@receiver(post_save, sender=CorpusAccessToken)
def record_change(sender: Any, instance: Any, raw: bool, **kwargs: Any) -> None:
    if raw:
        return
    # What the database holds now, which ``update_fields`` can limit.
    saved = sender._base_manager.get(pk=instance.pk)
    now, before = _state(saved), instance._state_before
    if before is None:
        _record(saved, "created", **now)
        return
    changed = {field: now[field] for field in now if now[field] != before[field]}
    if set(changed) == {"is_active"}:
        _record(saved, "activated" if changed["is_active"] else "deactivated")
    elif changed:
        _record(saved, "changed", **changed)


@receiver(pre_delete, sender=settings.AUTH_USER_MODEL)
def end_with_issuer(sender: Any, instance: Any, **kwargs: Any) -> None:
    """A token works for as long as whoever issued it could issue it
    (``CorpusAccessToken.why_invalid``). It is about to forget who that was."""
    for token in CorpusAccessToken.objects.filter(issued_by=instance, is_active=True):
        token.is_active = False
        token.save(update_fields=["is_active"])


@receiver(post_delete, sender=WorkerAccount)
@receiver(post_delete, sender=CorpusAccessToken)
def record_deletion(sender: Any, instance: Any, origin: Any, **kwargs: Any) -> None:
    """Not if it goes with its account or its corpus."""
    if getattr(origin, "model", type(origin)) is sender:
        _record(instance, "deleted")

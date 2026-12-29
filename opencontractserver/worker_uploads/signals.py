"""Keys that let a program upload, for the audit trail: who may, and from when to when.

Whichever way they change: through the services, in the admin or in a script. Only a bare
``QuerySet.update`` leaves no entry.
"""

from typing import Any

from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver

from opencontractserver.shared.access_events import record_credential
from opencontractserver.worker_uploads.models import CorpusAccessToken, WorkerAccount

_WATCHED = {
    WorkerAccount: ("is_active",),
    CorpusAccessToken: ("is_active", "expires_at", "can_push_authority_sections"),
}


def _state(row: Any) -> dict[str, Any]:
    return {field: getattr(row, field) for field in _WATCHED[type(row)]}


def _record(row: Any, event: str, **detail: Any) -> None:
    if isinstance(row, CorpusAccessToken):
        holder, detail["corpus"] = row.worker_account.user, row.corpus_id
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
    now, before = _state(instance), instance._state_before
    if update_fields := kwargs.get("update_fields"):
        now = {**(before or {}), **{f: v for f, v in now.items() if f in update_fields}}
    if before is None:
        changed, event = now, "created"
    else:
        changed = {field: now[field] for field in now if now[field] != before[field]}
        event = "changed"
    if not changed:
        return
    if set(changed) == {"is_active"}:
        event = "activated" if instance.is_active else "deactivated"
        changed = {}
    if changed.get("expires_at"):
        changed["expires_at"] = changed["expires_at"].isoformat()
    _record(instance, event, **changed)


@receiver(post_delete, sender=WorkerAccount)
@receiver(post_delete, sender=CorpusAccessToken)
def record_deletion(sender: Any, instance: Any, origin: Any, **kwargs: Any) -> None:
    """Not if it goes with its account or its corpus."""
    if getattr(origin, "model", type(origin)) is sender:
        _record(instance, "deleted")

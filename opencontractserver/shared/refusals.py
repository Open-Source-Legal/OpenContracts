"""The audit trail of refused writes.

A refusal is stored as a ``walls.AuditEvent``, next to the changes of rights: who tried,
which permission it takes and on which object. ``AUDIT_REFUSED_WRITES`` switches it off.
Visitors leave only the line in the application log, because there is nobody to name.

Nothing is stored while the answer is worked out. A refusal can roll the transaction back,
and its record would go with it. And whether somebody else's row exists must not show in
the time that an answer takes. So ``Refusals`` collects them and stores them afterwards: a
request when the response is out, a socket after each message, and a task at its end. What
is refused elsewhere, as in a script, is stored at once.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Any, NamedTuple

from celery.signals import task_postrun, task_prerun
from channels.db import database_sync_to_async
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import BigIntegerField, Model, QuerySet
from walls.ctypes import get_content_type
from walls.models import AuditEvent

from opencontractserver.constants.permissioning import (
    MAX_REFUSALS_AT_ONCE,
    WRITE_REFUSED,
)
from opencontractserver.shared.db_utils import in_event_loop, without_tree_walk

logger = logging.getLogger(__name__)
# Where ``log_denial`` has always written its line.
_access_log = logging.getLogger("opencontractserver.shared.services.authorization")


class _Refusal(NamedTuple):
    user_id: Any
    model: type[Model]
    pk: Any  # ``None`` for what concerns no row, such as creating one.
    permission: str


class Refusals:
    """Those of one request, message or task."""

    def __init__(self) -> None:
        self.known: dict[_Refusal, None] = {}
        # They count if the row turns out to be among one of these, or of all for ``None``.
        self.attempts: defaultdict[_Refusal, list[QuerySet | None]] = defaultdict(list)
        # Attempts that count without their row, because the row makes no difference.
        self.in_any_case: set[_Refusal] = set()
        # They count if there is such a row and the person cannot read it.
        self.unfound: dict[_Refusal, None] = {}
        self.is_stored = False

    @contextmanager
    def collecting(self) -> Iterator[None]:
        token = _collected.set(self)
        try:
            yield
        finally:
            _collected.reset(token)

    def store(self) -> None:
        """Whoever was refused gets their answer, whether or not this works."""
        if self.is_stored:
            return
        self.is_stored = True
        if self._people:
            try:
                self._store()
            except Exception:
                logger.exception("Could not store what %s were refused", self._people)

    async def store_from_loop(self) -> None:
        if self._people:
            await database_sync_to_async(self.store)()
        self.is_stored = True

    @property
    def _people(self) -> set[Any]:
        """Their IDs."""
        return {each.user_id for each in (*self.known, *self.attempts, *self.unfound)}

    def _store(self) -> None:
        with transaction.atomic():
            people = get_user_model().objects.in_bulk(self._people)
            real = _of_rows_that_exist(self.attempts)
            refused = [*self.known, *real]
            refused += [
                each._replace(pk=None) for each in self.in_any_case.difference(real)
            ]
            rows = {(each.user_id, each.model, each.pk) for each in refused}
            refused += [
                each
                for each in _unreadable(self.unfound, people)
                if (each.user_id, each.model, each.pk) not in rows
            ]
            refused = list(dict.fromkeys(refused))
            if len(refused) > MAX_REFUSALS_AT_ONCE:
                # Harmless ones must not crowd out those that matter most.
                hidden = set(
                    _unreadable([r for r in refused if r.pk is not None], people)
                )
                refused.sort(key=lambda refusal: refusal not in hidden)
            AuditEvent.objects.bulk_create(
                AuditEvent(
                    action=WRITE_REFUSED,
                    actor=people.get(user_id),
                    actor_repr=str(people.get(user_id) or user_id)[:255],
                    content_type=get_content_type(model),
                    object_pk="" if pk is None else str(pk),
                    permission=permission,
                )
                for user_id, model, pk, permission in refused[:MAX_REFUSALS_AT_ONCE]
            )
        if len(refused) > MAX_REFUSALS_AT_ONCE:
            logger.warning(
                "%s more refused writes of %s are not in the audit trail",
                len(refused) - MAX_REFUSALS_AT_ONCE,
                self._people,
            )


_collected: ContextVar[Refusals | None] = ContextVar("refused_writes", default=None)


@contextmanager
def _notes_on(user_id: Any) -> Iterator[Refusals]:
    refusals = _collected.get()
    if user_id is None or not settings.AUDIT_REFUSED_WRITES:
        yield Refusals()  # Nobody stores these.
    elif refusals is not None and not refusals.is_stored:
        yield refusals
    else:
        yield (at_once := Refusals())
        # No query may run on an event loop. The line in the log remains.
        if not in_event_loop():
            at_once.store()


def record(user_id: Any, model: type[Model], pk: Any, permission: str) -> None:
    """``pk`` is ``None`` for what concerns no row."""
    with _notes_on(user_id) as notes:
        notes.known[_Refusal(user_id, model, pk, permission)] = None


def record_attempt(
    user_id: Any,
    model: type[Model],
    pk: Any,
    permission: str,
    *,
    among: QuerySet | None = None,
    in_any_case: bool = False,
) -> None:
    """For a write that found no row with this ID among those it may change."""
    refusal = _Refusal(user_id, model, pk, permission)
    with _notes_on(user_id) as notes:
        notes.attempts[refusal].append(among)
        if in_any_case:
            notes.in_any_case.add(refusal)


def record_unseen(
    user_id: Any,
    model: type[Model],
    pks: Iterable[Any],
    permission: str,
    *,
    among: QuerySet | None = None,
) -> None:
    """For rows that a write went without, whether or not the write succeeded.

    They count like those of ``not_found``. All of them are stored together.
    """
    with _notes_on(user_id) as notes:
        for pk in pks:
            key = as_key(model, pk)
            if key is None:
                continue
            refusal = _Refusal(user_id, model, key, permission)
            if among is None:
                notes.unfound[refusal] = None
            else:
                notes.attempts[refusal].append(among)


class Write:
    """One mutation. What it did not find was refused, if it is refused itself."""

    def __init__(self) -> None:
        self.is_refused = True  # Also if it ends with an exception.
        self.unfound: list[tuple[_Refusal, QuerySet | None]] = []


_write: ContextVar[Write | None] = ContextVar("current_write", default=None)


@contextmanager
def writing() -> Iterator[Write]:
    write = Write()
    token = _write.set(write)
    try:
        yield write
    finally:
        _write.reset(token)
        for refusal, among in write.unfound if write.is_refused else ():
            user_id, model, pk, permission = refusal
            record_unseen(user_id, model, [pk], permission, among=among)


def not_found(
    user_id: Any,
    model: type[Model],
    pk: Any,
    permission: str,
    *,
    among: QuerySet | None = None,
) -> None:
    """A lookup by READ found nothing. That matters only for a write.

    It counts if the person cannot read the row, or if the row is ``among`` these.
    """
    write, pk = _write.get(), as_key(model, pk)
    if write is not None and pk is not None:
        write.unfound.append((_Refusal(user_id, model, pk, permission), among))


def write_line(user_id: Any, action: Any, model: type[Model], pk: Any) -> None:
    _access_log.info(
        "Access denied: user=%s action=%s object=%s:%s",
        user_id,
        action,
        model._meta.label,
        "" if pk is None else pk,
    )


def as_key(model: type[Model], pk: Any) -> Any:
    """What somebody sent as an ID, or ``None`` if it cannot be one."""
    try:
        key = model._meta.pk.to_python(pk)
    except (ValidationError, ValueError, TypeError, OverflowError):
        return None
    if isinstance(key, int) and abs(key) > BigIntegerField.MAX_BIGINT:
        return None
    if isinstance(key, str) and not key.isprintable():
        return None  # It would write lines of its own into the log.
    return key


def _of_rows_that_exist(
    attempts: dict[_Refusal, list[QuerySet | None]],
) -> list[_Refusal]:
    asked: defaultdict[tuple[type[Model], QuerySet | None], set[Any]]
    asked = defaultdict(set)
    for refusal, scopes in attempts.items():
        for among in scopes:
            asked[refusal.model, among].add(refusal.pk)
    there = {
        (model, among): _keys(
            model._default_manager.all() if among is None else among, pks
        )
        for (model, among), pks in asked.items()
    }
    return [
        refusal
        for refusal, scopes in attempts.items()
        if any(refusal.pk in there[refusal.model, among] for among in scopes)
    ]


def _unreadable(
    unfound: Iterable[_Refusal], people: dict[Any, Any]
) -> Iterator[_Refusal]:
    # The rules are built on this module.
    from opencontractserver.shared.services.authorization import corpuses

    asked: defaultdict[tuple[Any, type[Model]], list[_Refusal]] = defaultdict(list)
    for refusal in unfound:
        asked[refusal.user_id, refusal.model].append(refusal)
    for (user_id, model), refusals in asked.items():
        rows, pks = model._default_manager, {each.pk for each in refusals}
        try:
            readable = rows.visible_to_user(people.get(user_id))  # type: ignore[attr-defined]
        except (AttributeError, TypeError):
            continue  # No rule says who may read these.
        hidden = _keys(rows.all(), pks) - _keys(readable, pks)
        if hidden and model._meta.label == "documents.Document":
            # ``visible_to_user`` leaves out what a corpus opens to its readers.
            hidden -= _keys(corpuses.covered_documents(people.get(user_id)), hidden)
        yield from (each for each in refusals if each.pk in hidden)


def _keys(rows: QuerySet, pks: set[Any]) -> set[Any]:
    found = without_tree_walk(rows).filter(pk__in=pks)
    return set(found.values_list("pk", flat=True))


@asynccontextmanager
async def stored_afterwards() -> AsyncIterator[None]:
    """For one message of a socket, and for work that outlives the message."""
    refusals = Refusals()
    try:
        with refusals.collecting():
            yield
    finally:
        await refusals.store_from_loop()


@task_prerun.connect
def _collect_for_task(task: Any = None, **kwargs: Any) -> None:
    """An eager task belongs to the request that queued it, if there is one."""
    if _collected.get() is None:
        refusals = Refusals()
        task.request.refusals = refusals, _collected.set(refusals)


@task_postrun.connect
def _store_for_task(task: Any = None, **kwargs: Any) -> None:
    started = getattr(task.request, "refusals", None)
    if started is not None:
        refusals, token = started
        _collected.reset(token)
        refusals.store()

"""The audit trail of refusals.

A refusal is stored as a ``walls.AuditEvent``, next to the changes of rights: who tried,
which permission it takes, on which object, and in ``detail`` which way they came (``via``,
see ``audit_actor.coming_by``) and whether an ethical wall was the ``reason``. Visitors
leave only the line in the application log, because there is nobody to name.

* **A refused write** (``AUDIT_REFUSED_WRITES``) is one that some check said no to
  (``record``, ``record_attempt``), or that did not find what it needed (``not_found``
  while ``writing``).
* **A refused read** (``AUDIT_REFUSED_READS``) is a row that a person asked for by its ID
  or address and that they cannot read. A list that leaves out what they cannot read
  refuses nothing, and neither does a lookup that the application makes for itself, or
  about somebody else than the person behind the request.

Nothing is stored while the answer is worked out. A refusal can roll the transaction back,
and its record would go with it. And whether somebody else's row exists must not show in
the time that an answer takes. So ``Refusals`` collects them and stores them afterwards: a
request when the response is out, a socket after each message, and a task at its end. What
is refused elsewhere, as in a script, is stored at once.

What people open waits here for the same moment (``opened``, ``openings.py``).
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Any, NamedTuple

from celery.signals import task_postrun, task_prerun
from channels.db import database_sync_to_async
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import BigIntegerField, Model, QuerySet
from walls.ctypes import get_content_type
from walls.models import AuditEvent

from opencontractserver.constants.permissioning import (
    MAX_REFUSALS_AT_ONCE,
    READ_REFUSED,
    READ_REFUSED_ONCE_IN_SECONDS,
    WRITE_REFUSED,
)
from opencontractserver.shared.audit_actor import acting_id, credential, way_in
from opencontractserver.shared.audit_news import forget_news, is_news, news_key
from opencontractserver.shared.db_utils import in_event_loop, without_tree_walk
from opencontractserver.shared.openings import Opening, Openings, is_recorded
from opencontractserver.types.enums import PermissionTypes

logger = logging.getLogger(__name__)
# Where ``authorization.refused`` has always written its line.
_access_log = logging.getLogger("opencontractserver.shared.services.authorization")


class _Refusal(NamedTuple):
    user_id: Any
    model: type[Model]
    pk: Any  # ``None`` for what concerns no row, such as creating one.
    permission: str


class _Sought(NamedTuple):
    """A row that somebody named by something else than its ID, such as its address."""

    user_id: Any
    rows: QuerySet
    permission: str
    via: str
    token: Any


class Refusals:
    """Those of one request, message or task."""

    def __init__(self, *, at_once: bool = False) -> None:
        # Outside of all that. It may yet be rolled back, so nothing remembers that it was
        # stored: ``_is_news`` is for pages that ask again and again.
        self.at_once = at_once
        self.known: dict[_Refusal, None] = {}
        # They count if the row turns out to be among one of these, or of all for ``None``.
        self.attempts: defaultdict[_Refusal, list[QuerySet | None]] = defaultdict(list)
        # Attempts that count without their row, because the row makes no difference.
        self.in_any_case: set[_Refusal] = set()
        # They count if there is such a row and the person cannot read it.
        self.unfound: dict[_Refusal, None] = {}
        # The same for reads.
        self.unread: dict[_Refusal, None] = {}
        # And for a write or a read that named the row by something else than its ID.
        self.sought_to_write: list[_Sought] = []
        self.sought_to_read: list[_Sought] = []
        self.via: dict[_Refusal, str] = {}
        # What they came with, if not with a login (``audit_actor.credential``).
        self.tokens: dict[_Refusal, Any] = {}
        # How many rows the name could mean, if it was not one.
        self.one_of: dict[_Refusal, int] = {}
        # What was not refused.
        self.openings = Openings()
        self.is_stored = False

    @contextmanager
    def collecting(self) -> Iterator[None]:
        token = _collected.set(self)
        try:
            yield
        finally:
            _collected.reset(token)

    def store(self) -> None:
        """Whoever was refused gets their answer, whether or not this works. Writes come
        first, and do not go missing with the reads."""
        if self.is_stored:
            return
        self.is_stored = True
        self.openings.store()
        if not self._people:
            return
        writes = self._store(WRITE_REFUSED, self._refused_writes, MAX_REFUSALS_AT_ONCE)
        self._store(
            READ_REFUSED,
            lambda people: self._refused_reads(people, writes),
            max(MAX_REFUSALS_AT_ONCE - len(writes), 0),
        )

    def _store(
        self,
        action: str,
        find: Callable[[dict[Any, Any]], list[_Refusal]],
        left: int,
    ) -> list[_Refusal]:
        """At most ``left`` of what it finds, but all of that is returned.

        A read that is not stored, for whatever reason, is news again the next time.
        """
        stored: list[_Refusal] = []
        more = 0
        try:
            with transaction.atomic():
                people = get_user_model().objects.in_bulk(self._people)
                refused = find(people)
                for each in refused:
                    if len(stored) >= left:
                        more += 1
                    elif action != READ_REFUSED or self._is_news(each):
                        stored.append(each)
                self._write(action, stored, people)
        except Exception:
            logger.exception("Could not store what %s were refused", self._people)
            if action == READ_REFUSED:
                forget_news(self._key_of(each) for each in stored)
            return []
        if more:
            logger.warning(
                "%s more refusals of %s are not in the audit trail", more, self._people
            )
        return refused

    def _is_news(self, refusal: _Refusal) -> bool:
        return self.at_once or is_news(
            self._key_of(refusal), READ_REFUSED_ONCE_IN_SECONDS
        )

    def _key_of(self, refusal: _Refusal) -> str:
        user_id, model, pk, _ = refusal
        via, token = self.via.get(refusal, ""), self.tokens.get(refusal)
        return news_key(READ_REFUSED, user_id, model, pk, via, token)

    def came_by(self, refusal: _Refusal, via: str, token: Any) -> None:
        """The first attempt counts, if there are several."""
        if refusal not in self.via:
            self.via[refusal] = via
            if token is not None:
                self.tokens[refusal] = token

    @property
    def has_any(self) -> bool:
        return bool(self._people or self.openings)

    async def store_from_loop(self) -> None:
        if self.has_any:
            await database_sync_to_async(self.store)()
        self.is_stored = True

    @property
    def _people(self) -> set[Any]:
        """Their IDs."""
        by_id = (*self.known, *self.attempts, *self.unfound, *self.unread)
        by_name = (*self.sought_to_write, *self.sought_to_read)
        return {each.user_id for each in by_id} | {each.user_id for each in by_name}

    def _write(
        self, action: str, refused: list[_Refusal], people: dict[Any, Any]
    ) -> None:
        if not refused:
            return
        walled = _behind_a_wall(refused, people)
        AuditEvent.objects.bulk_create(
            AuditEvent(
                action=action,
                actor=people.get(each.user_id),
                actor_repr=str(people.get(each.user_id) or each.user_id)[:255],
                content_type=get_content_type(each.model),
                object_pk="" if each.pk is None else str(each.pk),
                permission=each.permission,
                detail={
                    **({"via": self.via[each]} if self.via.get(each) else {}),
                    **({"reason": "wall"} if each in walled else {}),
                    **({"one_of": self.one_of[each]} if each in self.one_of else {}),
                    **(self.tokens[each].audit_detail() if each in self.tokens else {}),
                },
            )
            for each in refused
        )

    def _refused_writes(self, people: dict[Any, Any]) -> list[_Refusal]:
        real = _of_rows_that_exist(self.attempts)
        refused = [*self.known, *real]
        for each in self.in_any_case.difference(real):
            refused.append(nameless := each._replace(pk=None))
            self.came_by(nameless, self.via.get(each, ""), self.tokens.get(each))
        rows = {(each.user_id, each.model, each.pk) for each in refused}
        unfound = {**self.unfound, **self._meant_by(self.sought_to_write)}
        refused += [
            each
            for each in _unreadable(unfound, people)
            if (each.user_id, each.model, each.pk) not in rows
        ]
        refused = list(dict.fromkeys(refused))
        if len(refused) > MAX_REFUSALS_AT_ONCE:
            # Harmless ones must not crowd out those that matter most.
            hidden = set(_unreadable([r for r in refused if r.pk is not None], people))
            refused.sort(key=lambda refusal: refusal not in hidden)
        return refused

    def _refused_reads(
        self, people: dict[Any, Any], writes: list[_Refusal]
    ) -> list[_Refusal]:
        """Without what a refused write says already."""
        asked = {**self.unread, **self._meant_by(self.sought_to_read)}
        said = {(each.user_id, each.model, each.pk) for each in writes}
        return [
            each
            for each in _unreadable(asked, people)
            if (each.user_id, each.model, each.pk) not in said
        ]

    def _meant_by(self, sought: list[_Sought]) -> dict[_Refusal, None]:
        """The rows with these names. One name can fit the rows of several owners.

        All of them, also if they are more than ``_store`` keeps. It says how many it
        left out, and ``one_of`` has to be right.
        """
        meant: dict[_Refusal, None] = {}
        for user_id, rows, permission, via, token in sought:
            keys = without_tree_walk(rows).order_by("pk").values_list("pk", flat=True)
            pks = list(keys)
            for pk in pks:
                refusal = _Refusal(user_id, rows.model, pk, permission)
                meant[refusal] = None
                self.came_by(refusal, via, token)
                if len(pks) > 1:
                    self.one_of[refusal] = len(pks)
        return meant


_collected: ContextVar[Refusals | None] = ContextVar("refusals", default=None)
_asking: ContextVar[bool] = ContextVar("only_asking", default=False)


@contextmanager
def only_asking() -> Iterator[None]:
    """Nobody attempts anything in here. An administrator wants to know what somebody may
    do, for instance. So neither the log nor the audit trail says that it was refused.
    """
    token = _asking.set(True)
    try:
        yield
    finally:
        _asking.reset(token)


@contextmanager
def _notes_on(user_id: Any, wanted: bool) -> Iterator[Refusals]:
    """``wanted`` is the setting for this kind of refusal."""
    refusals = _collected.get()
    if user_id is None or not wanted or _asking.get():
        yield Refusals()  # Nobody stores these.
    elif refusals is not None and not refusals.is_stored:
        yield refusals
    else:
        yield (at_once := Refusals(at_once=True))
        # No query may run on an event loop. The line in the log remains.
        if not in_event_loop():
            at_once.store()


def record(user_id: Any, model: type[Model], pk: Any, permission: str) -> None:
    """``pk`` is ``None`` for what concerns no row."""
    refusal = _Refusal(user_id, model, pk, permission)
    with _notes_on(user_id, settings.AUDIT_REFUSED_WRITES) as notes:
        notes.known[refusal] = None
        notes.came_by(refusal, way_in(), credential())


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
    with _notes_on(user_id, settings.AUDIT_REFUSED_WRITES) as notes:
        notes.attempts[refusal].append(among)
        notes.came_by(refusal, way_in(), credential())
        if in_any_case:
            notes.in_any_case.add(refusal)


def record_unseen(
    user_id: Any,
    model: type[Model],
    pks: Iterable[Any],
    permission: str,
    *,
    among: QuerySet | None = None,
    via: str | None = None,
) -> None:
    """For rows that a write went without, whether or not the write succeeded.

    They count like those of ``not_found``. All of them are stored together.
    """
    with _notes_on(user_id, settings.AUDIT_REFUSED_WRITES) as notes:
        for pk in pks:
            key = as_key(model, pk)
            if key is None:
                continue
            refusal = _Refusal(user_id, model, key, permission)
            notes.came_by(refusal, way_in() if via is None else via, credential())
            if among is None:
                notes.unfound[refusal] = None
            else:
                notes.attempts[refusal].append(among)


class _Unfound(NamedTuple):
    refusal: _Refusal
    among: QuerySet | None
    via: str


class Write:
    """One mutation or call that changes something. What it did not find was refused as
    a part of it if it is refused itself, and as a read otherwise."""

    def __init__(self) -> None:
        self.is_refused = True  # Also if it ends with an exception.
        self.unfound: list[_Unfound] = []
        self.sought: list[_Sought] = []
        self.opened: list[Opening] = []


_write: ContextVar[Write | None] = ContextVar("current_write", default=None)


@contextmanager
def writing() -> Iterator[Write]:
    write = Write()
    token = _write.set(write)
    try:
        yield write
    finally:
        _write.reset(token)
        for refusal, among, via in write.unfound:
            if write.is_refused:
                user_id, model, pk, permission = refusal
                record_unseen(user_id, model, [pk], permission, among=among, via=via)
            elif among is None:
                _record_unread(refusal, via)
        if not write.is_refused:
            for opening in write.opened:
                _record_opening(opening)
        for sought in write.sought:
            if write.is_refused:
                with _notes_on(sought.user_id, settings.AUDIT_REFUSED_WRITES) as notes:
                    notes.sought_to_write.append(sought)
            else:
                _record_sought(sought)


def not_found(
    user_id: Any,
    model: type[Model],
    pk: Any,
    permission: str,
    *,
    among: QuerySet | None = None,
) -> None:
    """A lookup by READ found nothing. The row may be hidden, or there is none.

    With ``among`` it is about a write only, and counts if the row is one of these: the
    person can read it, but not in the way that the write takes.
    """
    write, pk = _write.get(), as_key(model, pk)
    if pk is None:
        return
    refusal = _Refusal(user_id, model, pk, permission)
    if write is not None:
        write.unfound.append(_Unfound(refusal, among, way_in()))
    elif among is None:
        _record_unread(refusal, way_in())


def none_of(user_id: Any, rows: QuerySet, permission: str) -> None:
    """``not_found`` for somebody who named the row in another way, such as by address.

    ``rows`` are all that the name can mean, whoever may read them.
    """
    write = _write.get()
    sought = _Sought(user_id, rows, permission, way_in(), credential())
    if write is not None:
        write.sought.append(sought)
    else:
        _record_sought(sought)


def opened(user_id: Any, model: type[Model], pk: Any) -> None:
    """A lookup by READ found this row: the other end of ``not_found``.

    A write shows what it looked up only if it succeeds. Visitors leave no entry, and
    neither does a script, where nobody waits for an answer.
    """
    if not settings.AUDIT_OPENS or not is_recorded(model) or not _is_asking(user_id):
        return
    if (pk := as_key(model, pk)) is None:
        return
    opening = Opening(user_id, model, pk, way_in(), credential())
    if (write := _write.get()) is not None:
        write.opened.append(opening)
    else:
        _record_opening(opening)


def _record_opening(opening: Opening) -> None:
    refusals = _collected.get()
    if refusals is not None and not refusals.is_stored and not _asking.get():
        refusals.openings.add(opening)


def _record_unread(refusal: _Refusal, via: str) -> None:
    if _is_asking(refusal.user_id):
        with _notes_on(refusal.user_id, settings.AUDIT_REFUSED_READS) as notes:
            notes.unread[refusal] = None
            notes.came_by(refusal, via, credential())


def _record_sought(sought: _Sought) -> None:
    if _is_asking(sought.user_id):
        with _notes_on(sought.user_id, settings.AUDIT_REFUSED_READS) as notes:
            notes.sought_to_read.append(sought)


def _is_asking(user_id: Any) -> bool:
    """Whether this is the person behind the request. The application also looks things
    up for the recipient of a notice or the owner of a job, who asked for nothing."""
    return user_id is not None and user_id == acting_id()


def write_line(user_id: Any, action: Any, model: type[Model], pk: Any) -> None:
    if _asking.get():
        return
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


def _by_person_and_model(
    refusals: Iterable[_Refusal],
) -> dict[tuple[Any, type[Model]], list[_Refusal]]:
    grouped: defaultdict[tuple[Any, type[Model]], list[_Refusal]] = defaultdict(list)
    for refusal in refusals:
        grouped[refusal.user_id, refusal.model].append(refusal)
    return grouped


def _unreadable(
    unfound: Iterable[_Refusal], people: dict[Any, Any]
) -> Iterator[_Refusal]:
    """Those of rows that are there and that the person cannot read."""
    # The rules are built on this module.
    from opencontractserver.shared.services.authorization import corpuses

    for (user_id, model), refusals in _by_person_and_model(unfound).items():
        rows, pks = model._default_manager, {each.pk for each in refusals}
        person = people.get(user_id) or AnonymousUser()
        try:
            readable = rows.visible_to_user(person)  # type: ignore[attr-defined]
            hidden = _keys(rows.all(), pks) - _keys(readable, pks)
        except (AttributeError, TypeError):
            continue  # No rule says who may read these.
        if hidden and model._meta.label == "documents.Document":
            # ``visible_to_user`` leaves out what a corpus opens to its readers.
            hidden -= _keys(corpuses.covered_documents(person), hidden)
        yield from (each for each in refusals if each.pk in hidden)


def _behind_a_wall(refusals: list[_Refusal], people: dict[Any, Any]) -> set[_Refusal]:
    """Those that an ethical wall around the object stands behind."""
    from opencontractserver.shared.services.authorization.actions import VERBS
    from opencontractserver.shared.services.authorization.ethical_walls import (
        rows_behind_walls,
    )
    from opencontractserver.shared.services.authorization.policies import parents_of

    actions = {verb: action for action, verb in VERBS.items()}
    actions["crud"] = PermissionTypes.CRUD
    behind = set()
    for (user_id, model), group in _by_person_and_model(refusals).items():
        for permission in {each.permission for each in group}:
            alike = [
                each
                for each in group
                if each.permission == permission and each.pk is not None
            ]
            action = actions.get(permission.partition("_")[0], PermissionTypes.READ)
            walled = rows_behind_walls(
                model, people.get(user_id), action, parents_of(model)
            )
            hidden = _keys(walled, {each.pk for each in alike})
            behind |= {each for each in alike if each.pk in hidden}
    return behind


def _keys(rows: QuerySet, pks: set[Any]) -> set[Any]:
    found = without_tree_walk(rows).filter(pk__in=pks)
    return set(found.values_list("pk", flat=True))


@contextmanager
def stored_separately() -> Iterator[None]:
    """For one of several jobs that a task works off, each for somebody else."""
    refusals = Refusals()
    try:
        with refusals.collecting():
            yield
    finally:
        refusals.store()


def hand_over() -> Openings:
    """What has been opened so far, for work that outlives the message or request and has to
    store it. A socket has one thread for the database, and that work needs it next."""
    openings = Openings()
    if (current := _collected.get()) is not None:
        openings, current.openings = current.openings, openings
    return openings


@asynccontextmanager
async def stored_afterwards(openings: Openings | None = None) -> AsyncIterator[None]:
    """For one message of a socket, and for work that outlives the message. ``openings``
    come from ``hand_over``."""
    refusals = Refusals()
    if openings is not None:
        refusals.openings = openings
    try:
        with refusals.collecting():
            yield
    finally:
        await refusals.store_from_loop()


_storing: set[asyncio.Task[None]] = set()  # The loop itself keeps no reference.


@asynccontextmanager
async def stored_in_the_background() -> AsyncIterator[None]:
    """For an answer that is sent after this returns, by something that cannot say when.

    An MCP session over SSE is one: the request that carried the call is over by then. The
    answer does not wait for this, so nobody can tell from it what was stored.
    """
    if (current := _collected.get()) is not None and not current.is_stored:
        yield  # The request around it does that.
        return
    refusals = Refusals()
    try:
        with refusals.collecting():
            yield
    finally:
        if refusals.has_any:
            task = asyncio.create_task(refusals.store_from_loop())
            _storing.add(task)
            task.add_done_callback(_storing.discard)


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

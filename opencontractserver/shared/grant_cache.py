"""The grants on single objects, remembered while a request is answered.

They are kept with everything else that access checks remember (``request_memo``), with
one entry for a person and a row. So nothing is remembered outside a request or a decision,
and nothing hangs on the rows. ``load_grants`` looks up many rows at once.

Whoever writes grants does it in ``permission_grant_change``. A change of group membership
or of a permission calls ``grants_changed``. Either makes everything useless that this
process remembers about grants, also in requests that other threads are answering
(``GrantSnapshot``). An entry that was read from grants that are not committed is useless
once they are rolled back.
"""

from __future__ import annotations

import threading
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from copy import copy
from functools import partial
from typing import Any, NamedTuple

from django.apps import apps
from django.db import DEFAULT_DB_ALIAS, transaction
from django.db.models import Model

from opencontractserver.shared.audit_actor import naming_the_actor
from opencontractserver.shared.request_memo import forget_memos, request_memo

_lock = threading.Lock()
_changes: Counter[str] = Counter()  # How often the grants of each database changed.


def _count_change(alias: str) -> None:
    with _lock:
        _changes[alias] += 1


def grants_changed(using: Any = None) -> None:
    """What was remembered about grants is out of date.

    At once for this connection, and for the others when the change is committed.
    """
    connection = transaction.get_connection(using)
    _count_change(connection.alias)
    if connection.in_atomic_block:
        transaction.on_commit(
            partial(_count_change, connection.alias), using=connection.alias
        )
    forget_memos()


def _place(instance) -> tuple[Any, ...]:
    """Which row of which database ``instance`` is, however often it was loaded."""
    using = getattr(getattr(instance, "_state", None), "db", None) or DEFAULT_DB_ALIAS
    return (using, instance._meta.label_lower, instance.pk)


class _TransactionRead:
    """One commit callback shared by reads in the current savepoint scope.

    Django removes callbacks on rollback. Inspecting its callback queue also
    catches rollback when an Atomic object is reused, without adding SQL or
    wrapping callers' transactions. One indexed comparison validates a read;
    a changed callback position conservatively expires it.
    """

    def __init__(self, connection):
        self.connection = connection
        self.savepoints = tuple(connection.savepoint_ids)
        self.committed = False
        self.callback: Callable[[], None] | None = self._commit
        self.index = len(connection.run_on_commit)
        transaction.on_commit(self.callback, using=connection.alias)

    def _commit(self):
        self.committed = True
        self.callback = None

    def valid(self):
        pending = self.connection.run_on_commit
        return self.committed or (
            self.index < len(pending) and pending[self.index][1] is self.callback
        )


def _read_context(connection):
    if not connection.in_atomic_block:
        return None
    marker = getattr(connection, "_oc_grant_cache_transaction", None)
    if (
        marker is None
        or marker.committed
        or marker.savepoints != tuple(connection.savepoint_ids)
        or not marker.valid()
    ):
        marker = _TransactionRead(connection)
        connection._oc_grant_cache_transaction = marker
    return marker


class GrantSnapshot:
    """When grants were read: on which connection, in which transaction, and after how
    many changes.

    It is of use on its own connection only, so grants that are not committed never
    reach another one.
    """

    def __init__(self, connection):
        connection.validate_no_broken_transaction()
        self.connection = connection
        self.transaction = _read_context(connection)
        self.changes = _changes[connection.alias]

    def valid(self, connection):
        connection.validate_no_broken_transaction()
        marker = self.transaction
        return (
            self.connection is connection
            and self.changes == _changes[connection.alias]
            and (marker is None or marker.valid())
        )


class _Held(NamedTuple):
    """Codenames of the permissions that somebody holds on one row, also by group."""

    read: GrantSnapshot
    codenames: frozenset[str]


def grant_table(model: type[Model], *, groups: bool = False) -> Any:
    """The model that stores grants on ``model``. Some models have none."""
    name = model._meta.model_name
    if name is None:
        raise RuntimeError(f"Concrete manager invoked on abstract model {model}")
    kind = "group" if groups else "user"
    try:
        return apps.get_model(model._meta.app_label, f"{name}{kind}objectpermission")
    except (LookupError, ImportError):
        return None


def granted_codenames(user, instance) -> frozenset[str]:
    """The permissions that ``user`` was granted on ``instance``. At most one query."""
    if user.id is None:  # A visitor without an account.
        return frozenset()
    return _held([instance], user)[instance.pk].codenames


def load_grants(rows: Iterable[Model], user: Any) -> None:
    """Remember the grants of ``user`` on loaded ``rows`` of one model, in one query."""
    _held(list(rows), user)


def _held(rows: list[Any], user: Any) -> dict[Any, _Held]:
    memo = request_memo("grants")
    held: dict[Any, _Held] = {}
    unknown = set()
    outdated = False
    connection = transaction.get_connection(rows[0]._state.db) if rows else None
    for row in rows:
        known = memo.get((*_place(row), user.id))
        if known is not None and known.read.valid(connection):
            held[row.pk] = known
        else:
            unknown.add(row.pk)
            outdated |= known is not None
    if unknown:
        using, label, _ = _place(rows[0])
        if outdated:
            # Then so is the rest of the page. It is asked about one row at a time, and
            # this way it takes one more query and not one for each.
            unknown.update(
                pk
                for (*place, pk, holder), known in memo.items()
                if (*place, holder) == (using, label, user.id)
                and not known.read.valid(connection)
            )
        # Taken before the query. A change of rights during it makes them invalid.
        read = GrantSnapshot(connection)
        found = _query(type(rows[0]), using, unknown, user)
        for pk in unknown:
            held[pk] = memo[using, label, pk, user.id] = _Held(
                read, frozenset(found[_key(type(rows[0]), pk)])
            )
    return held


def _key(model: type[Model], pk: Any) -> Any:
    """An ID as the database returns it. An instance can be built with a string."""
    return model._meta.pk.to_python(pk)


def _query(
    model: type[Model], using: str, pks: Iterable[Any], user: Any
) -> defaultdict[Any, set[str]]:
    """The codenames by row, granted to the user or to one of their groups."""

    def grants(groups: bool, **holder: Any) -> Any:
        table = grant_table(model, groups=groups)._default_manager.using(using)
        return table.filter(content_object_id__in=pks, **holder).values_list(
            "content_object_id", "permission__codename"
        )

    direct = grants(False, user_id=user.id)
    by_group = grants(True, group_id__in=user.groups.values("pk"))
    found: defaultdict[Any, set[str]] = defaultdict(set)
    for pk, codename in direct.union(by_group):
        found[pk].add(codename)
    return found


def model_permission_grants(user) -> frozenset[str]:
    """The permissions on whole models that ``user`` holds, as ``app.codename``."""
    memo = request_memo("grants on models")
    # The account itself can be switched off, or changed to a superuser.
    key = (user.pk, user.is_active, user.is_superuser)
    # A visitor is no row of a database.
    using = getattr(getattr(user, "_state", None), "db", None)
    connection = transaction.get_connection(using)
    known = memo.get(key)
    if known is None or not known[0].valid(connection):
        read = GrantSnapshot(connection)
        # A copy, because Django stores the answer on the user it is asked about.
        known = memo[key] = (read, frozenset(copy(user).get_all_permissions()))
    return known[1]


@contextmanager
def permission_grant_change(instance):
    """Around direct writes of grants on ``instance``: they are committed together, and
    what was remembered is out of date.

    The audit trail names the person behind the request or task as their author. Whether
    that person may grant anything is up to the caller.
    """
    using = getattr(getattr(instance, "_state", None), "db", None)
    with transaction.atomic(using), naming_the_actor():
        yield
        grants_changed(using)

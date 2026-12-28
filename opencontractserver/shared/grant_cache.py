"""The grants on single objects, remembered while a request is answered.

They are kept with everything else that access checks remember (``request_memo``), with
one entry for a person and a row. So nothing is remembered outside a request or a decision,
and nothing hangs on the rows. ``load_grants`` looks up many rows at once.

An entry says when it was read (``GrantSnapshot``). Whoever writes grants does it in
``permission_grant_change``. A change of group membership or of a permission calls
``invalidate_actor_grants``. Either makes older entries useless wherever they are held, also
in requests that other threads are answering. An entry that was read from grants that are
not committed is useless once they are rolled back.
"""

from __future__ import annotations

import threading
from collections import defaultdict
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from copy import copy
from typing import Any, NamedTuple
from weakref import WeakValueDictionary

from django.apps import apps
from django.db import DEFAULT_DB_ALIAS, transaction
from django.db.models import BooleanField, Model, Value

from opencontractserver.shared.audit_actor import naming_the_actor
from opencontractserver.shared.request_memo import forget_memos, request_memo


class _RevisionState(NamedTuple):
    writes: int = 0
    commits: int = 0
    connection: Any = None


class _GrantRevision:
    """Expire dependent snapshots on writes and foreign reads again on commit."""

    def __init__(self):
        self.state = _RevisionState()

    def invalidate(self, connection):
        with _revision_lock:
            self.state = self.state._replace(writes=self.state.writes + 1)

        def committed():
            with _revision_lock:
                self.state = self.state._replace(
                    commits=self.state.commits + 1, connection=connection
                )

        if connection.in_atomic_block:
            transaction.on_commit(committed, using=connection.alias)
        else:
            committed()


_revision_lock = threading.Lock()
_revisions: WeakValueDictionary[tuple, _GrantRevision] = WeakValueDictionary()


def _revision(key):
    with _revision_lock:
        revision = _revisions.get(key)
        if revision is None:
            revision = _revisions[key] = _GrantRevision()
        return revision


def grant_revision(instance, user_id):
    """Share a revision while cached snapshots or a pending write need it."""
    if getattr(instance, "pk", None) is None:
        return None
    return _revision((*_place(instance), user_id))


def _place(instance) -> tuple[Any, ...]:
    """Which row of which database ``instance`` is, however often it was loaded."""
    using = getattr(getattr(instance, "_state", None), "db", None) or DEFAULT_DB_ALIAS
    return (using, instance._meta.label_lower, instance.pk)


def invalidate_actor_grants(user_ids, *, using):
    """Expire actor snapshots; ``None`` targets all permission reads for the DB.

    Reverse clears, group model-grant changes and cascade deletes use the
    conservative DB scope without querying affected actors. Pending writes
    retain revisions until commit.
    """
    connection = transaction.get_connection(using)
    for user_id in user_ids:
        _revision((connection.alias, user_id)).invalidate(connection)
    forget_memos()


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
    """Connection, transaction and grant revisions observed before a read.

    It is of use on its own connection only, so grants that are not committed never
    reach another one.
    """

    def __init__(self, connection, revision=None, *, user_id=None):
        connection.validate_no_broken_transaction()
        self.connection = connection
        self.transaction = _read_context(connection)
        # Permission deletion also revokes direct grants that exclude groups.
        revisions = [_revision((connection.alias, None))]
        if revision is not None:
            revisions.append(revision)
        if user_id is not None:
            revisions.append(_revision((connection.alias, user_id)))
        self.revisions = [(item, item.state) for item in revisions]

    def valid(self, connection):
        connection.validate_no_broken_transaction()
        marker = self.transaction
        if marker is not None and not marker.valid():
            return False
        if self.connection is not connection:
            return False
        # A writer's own final reads stay warm after commit. Other connections
        # may have read the old committed rows while this write was pending.
        for revision, state in self.revisions:
            current = revision.state
            if state.writes != current.writes or (
                state.commits != current.commits
                and current.connection is not self.connection
            ):
                return False
        return True


class _Held(NamedTuple):
    """Codenames of the permissions that somebody holds on one row."""

    read: GrantSnapshot
    own: frozenset[str]
    # Including those that come through a group.
    all: frozenset[str]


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


def granted_codenames(user, instance, *, include_groups: bool = True) -> frozenset[str]:
    """The permissions that ``user`` was granted on ``instance``. At most one query."""
    if user.id is None:  # A visitor without an account.
        return frozenset()
    held = _held([instance], user)[instance.pk]
    return held.all if include_groups else held.own


def load_grants(rows: Iterable[Model], user: Any) -> None:
    """Remember the grants of ``user`` on loaded ``rows`` of one model, in one query."""
    _held(list(rows), user)


def _held(rows: list[Any], user: Any) -> dict[Any, _Held]:
    memo = request_memo("grants")
    held: dict[Any, _Held] = {}
    unknown = []
    connection = transaction.get_connection(rows[0]._state.db) if rows else None
    for row in rows:
        known = memo.get((*_place(row), user.id))
        if known is not None and known.read.valid(connection):
            held[row.pk] = known
        elif row.pk not in held:
            unknown.append(row)
    if unknown:
        # Taken before the query. A change of rights during it makes them invalid.
        reads = {
            row.pk: GrantSnapshot(
                connection, grant_revision(row, user.id), user_id=user.id
            )
            for row in unknown
        }
        own, every = _query(unknown, user)
        for row in unknown:
            held[row.pk] = memo[(*_place(row), user.id)] = _Held(
                reads[row.pk], frozenset(own[_key(row)]), frozenset(every[_key(row)])
            )
    return held


def _key(row: Any) -> Any:
    """Its ID as the database returns it. An instance can be built with a string."""
    return row._meta.pk.to_python(row.pk)


def _query(rows: list[Any], user: Any) -> tuple[Any, Any]:
    """The codenames by row: the user's own, and all of them."""
    model, using = type(rows[0]), rows[0]._state.db
    pks = [row.pk for row in rows]

    def grants(groups: bool, **holder: Any) -> Any:
        table = grant_table(model, groups=groups)._default_manager.using(using)
        return (
            table.filter(content_object_id__in=pks, **holder)
            .annotate(is_own=Value(not groups, output_field=BooleanField()))
            .values_list("content_object_id", "permission__codename", "is_own")
        )

    own: defaultdict[Any, set[str]] = defaultdict(set)
    every: defaultdict[Any, set[str]] = defaultdict(set)
    direct = grants(False, user_id=user.id)
    by_group = grants(True, group_id__in=user.groups.values("pk"))
    for pk, codename, is_own in direct.union(by_group):
        every[pk].add(codename)
        if is_own:
            own[pk].add(codename)
    return own, every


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
        read = GrantSnapshot(connection, user_id=user.pk)
        # A copy, because Django stores the answer on the user it is asked about.
        known = memo[key] = (read, frozenset(copy(user).get_all_permissions()))
    return known[1]


def invalidate_permission_grants(instance, user_id) -> None:
    """Forget what is remembered about the grants of one person on one row."""
    revision = grant_revision(instance, user_id)
    if revision is not None:
        revision.invalidate(transaction.get_connection(instance._state.db))
    forget_memos()


@contextmanager
def permission_grant_change(instance, user_id=None, *, groups=False):
    """Commit a caller-authorized grant change and its invalidation together.

    The audit trail names the person behind the request or task as its author.
    Group edits expire permission snapshots for this database without
    enumerating members. Actor/public/creator policy stays with the caller.
    """
    using = getattr(getattr(instance, "_state", None), "db", None)
    with transaction.atomic(using), naming_the_actor():
        yield
        if groups:
            invalidate_actor_grants((None,), using=using)
        else:
            invalidate_permission_grants(instance, user_id)

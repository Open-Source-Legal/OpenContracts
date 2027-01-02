"""Ethical walls at the authorization choke points.

A wall (``walls.models.Wall``) takes access away and overrides every other
rule here: creator, public flag, direct grant, group grant. Nothing in this
module does anything unless ``WALLS_ENFORCE_WALLS`` is on; with it off no
query changes and no query is added. With it on, one short query finds out which
walls stand in the way of the user (:func:`_walls_in_the_way`). Where there is none, the
queries stay as they are too.

``policies`` asks about the wall around the row itself, for every model and action.
``standard.by_own_rights`` and ``has_own_rights`` call in here for what a rule asks about
parents, so every rule built on them inherits walls. Two kinds of rule need more:

* a rule that lets membership of a readable corpus stand in for READ on the
  document starts from ``corpuses.covered_paths``, which applies the wall
  around a single document;
* a rule that lets someone in for a reason of its own ("the user wrote it",
  "the user moderates it") adds :func:`scope_fence` or :func:`scope_walled`.

What else a wall covers is in ``wall_cover.py``. See ``docs/permissioning/ethical_walls.md``.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from typing import Any

from django.db.models import (
    BigIntegerField,
    Case,
    CharField,
    F,
    Model,
    Q,
    QuerySet,
    When,
)
from django.db.models.functions import Cast
from walls import barriers
from walls.ctypes import get_content_type
from walls.models import Wall, WallObject

from opencontractserver.annotations.models import LabelSet
from opencontractserver.constants.permissioning import MAX_WALLED_IDS
from opencontractserver.conversations.models import Conversation
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.shared.audit_actor import upload_token
from opencontractserver.shared.db_utils import in_event_loop, without_tree_walk
from opencontractserver.shared.request_memo import current_scope, request_memo
from opencontractserver.types.enums import PermissionTypes as P

from .actions import VERBS, components

# An ID as ``str`` writes it: "1", and not "01" or "x". PostgreSQL and SQLite read this alike.
_A_NUMBER = r"\A[1-9][0-9]{0,17}\Z"


def _codenames(model: type[Model], action: P) -> frozenset[str]:
    """The permissions ``action`` takes. Nobody changes what they cannot read."""
    actions = {P.READ, *components(action)}
    name = model._meta.model_name
    return frozenset(f"{VERBS[needed]}_{name}" for needed in actions if needed in VERBS)


def _whose(user: Any) -> Any:
    """The person whose walls count when a rule asks about ``user``.

    What a worker uploads belongs to the owner of the corpus, and the rules on the way ask
    about the owner. A wall keeps people out, and it is the worker that comes in.
    """
    token = upload_token()
    if token is None or user is None or not barriers.enforced_for(None):
        return user
    return token.worker_account.user if user.pk == token.corpus.creator_id else user


def _walls_in_the_way(user: Any) -> dict[int, frozenset[str | None]] | None:
    """What each wall that stands in the way of ``user`` takes from them, by its ID.

    That is codenames of permissions, and ``None`` for a wall that takes all of them. A
    screen counts for the people on it, a restricted wall for everyone who is not.

    The answer is worth a query only where it is remembered, for a request or for one
    decision (``request_memo``). Without either, or inside an event loop, where a query
    fails, nobody asks. The result is then ``None``: any wall may count.
    """
    user = _whose(user)
    if not barriers.enforced_for(user):
        return {}
    memo = request_memo("ethical walls of a user")
    key = _person(user)
    if key not in memo:
        if current_scope() is None or in_event_loop():
            return None
        walls = barriers.applicable_walls(user).order_by()
        taken: defaultdict[int, set[str | None]] = defaultdict(set)
        for wall, codename in walls.values_list("pk", "permissions__codename"):
            taken[wall].add(codename)
        memo[key] = {wall: frozenset(names) for wall, names in taken.items()}
    return memo[key]


def _taken_away(user: Any) -> frozenset[str | None] | None:
    """Everything that ``_walls_in_the_way`` take from ``user`` somewhere."""
    walls = _walls_in_the_way(user)
    return None if walls is None else frozenset[str | None]().union(*walls.values())


def _person(user: Any) -> tuple[bool, Any]:
    """A visitor can be on a screen, under the "Anonymous" account. Nobody cannot."""
    return user is None, getattr(user, "pk", None)


def walls_for(user: Any) -> list[int]:
    """The IDs of the walls in the way of ``user``. Numbers that are kept longer than a
    request hold for as long as these are the same."""
    walls: Any = _walls_in_the_way(user)
    if walls is None:  # Nothing is remembered here, so this looks them up itself.
        walls = barriers.applicable_walls(_whose(user)).values_list("pk", flat=True)
    return sorted(walls)


def applies(user: Any, model: type[Model], action: P = P.READ) -> bool:
    """Whether a wall may keep ``user`` from doing this to some ``model`` row."""
    taken = _taken_away(user)
    if not taken:
        return taken is None
    return not taken.isdisjoint({None, *_codenames(model, action)})


def is_named(user: Any, model: type[Model], action: P) -> bool:
    """Whether a wall for ``user`` names this permission of ``model`` itself."""
    taken = _taken_away(user)
    return taken is None or not taken.isdisjoint(_codenames(model, action))


def fence(model: type[Model], user: Any, action: P = P.READ) -> Q:
    """``Q`` matching the rows of ``model`` that no wall keeps ``user`` away from.

    Empty when walls do not apply, and an empty ``Q`` leaves a query as it is.
    """
    if not applies(user, model, action):
        return Q()
    return ~_among(_closed(user, model, action))


def walled(user: Any, instance: Model, permission: P) -> bool:
    """Whether a wall stands between ``user`` and ``instance`` for ``permission``.

    A request remembers the answer (``look_up_walls``).
    """
    if instance.pk is None:
        return False
    return _walled(user, type(instance), [instance.pk], permission)[0]


def unwalled(user: Any, rows: Iterable[Any]) -> list[Any]:
    """Those of loaded ``rows``, of one model, that no wall keeps ``user`` from reading."""
    rows = list(rows)
    look_up_walls(user, rows, (P.READ,))
    return [row for row in rows if not walled(user, row, P.READ)]


def walled_people(row: Model) -> Q:
    """``Q`` on accounts matching those whom a wall keeps from reading ``row``."""
    codename = f"{VERBS[P.READ]}_{row._meta.model_name}"
    return barriers.WallRing(row).walled_users_q(codename)


def look_up_walls(user: Any, rows: list[Any], actions: Any) -> None:
    """Remember the answers of ``walled`` for all ``rows`` of one model at once."""
    pks = list({row.pk for row in rows} - {None})
    for action in actions if pks else ():
        _walled(user, type(rows[0]), pks, action)


def _walled(user: Any, model: type[Model], pks: list[Any], permission: P) -> list[bool]:
    """For each ID whether a wall stands before it. At most one query.

    Permissions that no wall names share one answer: what the walls say that take
    everything. A row that is newer than what the request remembers may be missing
    (``_remembered``), until the next request or ``forget_memos``.
    """
    user = _whose(user)
    taken = _taken_away(user)
    if taken == frozenset():
        return [False] * len(pks)
    names = _codenames(model, permission)
    if taken is not None:
        names &= taken
        if not names and None not in taken:
            return [False] * len(pks)
    memo = request_memo("ethical walls")
    place = (_person(user), model._meta.label_lower, names)
    unknown = [pk for pk in pks if (*place, pk) not in memo]
    if unknown:
        closed = _remembered(user, model, names)
        if closed is None:
            blocked = barriers.blocked_any_q(user, model, names)
            rows = without_tree_walk(model._base_manager.filter(pk__in=unknown))
            closed = frozenset(rows.filter(blocked).values_list("pk", flat=True))
        memo.update({(*place, pk): pk in closed for pk in unknown})
    return [memo[*place, pk] for pk in pks]


def _naming(user: Any, names: frozenset[str]) -> frozenset[int] | None:
    """The walls in the way of ``user`` that take everything or one of ``names``."""
    walls = _walls_in_the_way(user)
    if walls is None:
        return None
    return frozenset(
        wall for wall, taken in walls.items() if None in taken or names & taken
    )


def _remembered(
    user: Any, model: type[Model], names: frozenset[str]
) -> frozenset[Any] | None:
    """What ``_closed`` has found out in this request, if that was a list of IDs."""
    found = request_memo("rows behind walls").get((_naming(user, names), model))
    return frozenset(found) if isinstance(found, tuple) else None


def _closed(user: Any, model: type[Model], action: P) -> tuple[Any, ...] | QuerySet:
    """The IDs of the ``model`` rows that a wall keeps ``user`` from.

    A request looks them up once, where every list and every rule used to repeat the
    subquery. More than ``MAX_WALLED_IDS`` stay a subquery, and so do those of a query
    that is built where nothing is remembered or no query can run.
    """
    user = _whose(user)
    names = _codenames(model, action)
    walls = _naming(user, names)
    if walls is None or in_event_loop():
        blocked = barriers.blocked_any_q(user, model, names)
        return without_tree_walk(model._base_manager.filter(blocked)).values("pk")
    return _rows_behind(walls, model)


def _rows_behind(
    walls: frozenset[int], model: type[Model]
) -> tuple[Any, ...] | QuerySet:
    """The IDs of the ``model`` rows that ``walls`` are around, or around a parent.

    The same rows as ``barriers.blocked_any_q``. That asks for the walls of a person, for
    the parents of a row and for theirs in one query, which takes Django longer to put
    together than the database to answer. Here each model starts from what was found for
    its parents (``wall_cover.register_cascades``).
    """
    memo, key = request_memo("rows behind walls"), (walls, model)
    if key not in memo:
        ctype = get_content_type(model)
        around = WallObject.objects.filter(wall__in=walls, content_type=ctype)
        keys = _keys_in(around, model).values_list("key", flat=True)
        found = tuple(keys[: MAX_WALLED_IDS + 1])
        if len(found) <= MAX_WALLED_IDS:
            closed = Q(pk__in=found)
        else:
            closed = Q(pk__in=_keys_in(around, model))
        through_parents = False
        for parent, via in barriers.cascades_for(model) if walls else ():
            pks = _rows_behind(walls, parent)
            if pks != ():
                closed |= via(pks) if callable(via) else Q(**{f"{via}__in": pks})
                through_parents = True
        rows = without_tree_walk(model._base_manager.filter(closed)).order_by()
        if through_parents:
            found = tuple(rows.values_list("pk", flat=True)[: MAX_WALLED_IDS + 1])
        memo[key] = found if len(found) <= MAX_WALLED_IDS else rows.values("pk")
    return memo[key]


def _keys_in(around: QuerySet, model: type[Model]) -> QuerySet:
    """The IDs of the ``model`` rows that these ``WallObject`` rows name, as ``key``.

    The column holds the IDs of every model as text, and what somebody has typed in. So a
    number is read as one only if it is written like one (``_A_NUMBER``), and only after a
    look at the model. Anything else names no row."""
    if isinstance(model._meta.pk, CharField):  # Such as an analyzer.
        return around.annotate(key=F("object_pk")).values("key")
    number = Cast("object_pk", BigIntegerField())
    ctype = get_content_type(model)
    written = When(content_type=ctype, object_pk__regex=_A_NUMBER, then=number)
    numbers = around.annotate(key=Case(written, output_field=BigIntegerField()))
    return numbers.filter(key__isnull=False).values("key")


def _among(ids: tuple[Any, ...] | QuerySet, lookup: str = "pk") -> Q:
    return Q(**{f"{lookup}__in": ids})


def walled_rows(model: type[Model], user: Any, action: P = P.READ) -> QuerySet:
    """The rows of ``model`` that a wall keeps ``user`` from reading, or changing."""
    if not applies(user, model, action):
        return model._base_manager.none()
    closed = _among(_closed(user, model, action))
    return without_tree_walk(model._base_manager.filter(closed))


def closed_to_some_readers(corpus: Corpus, model: type[Model]) -> Q:
    """``Q`` matching the ``model`` rows that a wall keeps a reader of ``corpus`` from.

    For what all of its readers are shown alike, such as a count. A wall that closes the
    corpus itself does not count: whoever is behind it is shown nothing of the corpus.
    """
    if not barriers.enforced_for(None):
        return Q(pk__in=[])
    around = WallObject.objects.filter(
        wall__in=_walls_on_reading(Corpus).values("pk"),
        content_type=get_content_type(Corpus),
        object_pk=str(corpus.pk),
    )
    walls = _walls_on_reading(model).exclude(pk__in=around.values("wall_id"))
    return _among(_rows_behind(frozenset(walls.values_list("pk", flat=True)), model))


def _walls_on_reading(model: type[Model]) -> QuerySet:
    """The walls in force that take READ on ``model`` rows from somebody."""
    read = f"{VERBS[P.READ]}_{model._meta.model_name}"
    named = Q(permissions__isnull=True) | Q(permissions__codename=read)
    return Wall.objects.in_force().filter(named)


def rows_behind_walls(
    model: type[Model], user: Any, action: P = P.READ, parents: tuple[str, ...] = ()
) -> QuerySet:
    """``walled_rows``, and those with a wall around one of their ``parents``, which are
    foreign keys. For the audit trail, which gives the reason. It decides nothing."""
    closed = Q(pk__in=walled_rows(model, user, action).values("pk"))
    for name in parents:
        parent: Any = model._meta.get_field(name).related_model
        if applies(user, parent, action):
            closed |= _among(_closed(user, parent, action), name)
    return without_tree_walk(model._base_manager.filter(closed))


def scope_fence(
    user: Any,
    action: P = P.READ,
    /,
    *,
    corpus: str | None = None,
    document: str | None = None,
    label_set: str | None = None,
    conversation: str | None = None,
) -> Q:
    """``Q`` matching rows whose corpus, document and so on are not walled off.

    Each argument is the lookup from the row being filtered to that parent. Use
    this where a rule lets a user see a row without asking whether they may still
    read the matter it belongs to, or whether a legal hold forbids to change it.
    Empty when walls do not apply.
    """
    outside = Q()

    parents = (
        (corpus, Corpus),
        (document, Document),
        (label_set, LabelSet),
        (conversation, Conversation),
    )
    for lookup, model in parents:
        if lookup is not None and applies(user, model, action):
            outside &= ~_among(_closed(user, model, action), lookup)
    return outside


def scope_walled(user: Any, row: Model, action: P = P.READ, /, **fields: str) -> bool:
    """Whether the corpus or document ``row`` belongs to is walled off.

    The single-object form of :func:`scope_fence`, for foreign keys of ``row`` itself. A
    request remembers the answers, and ``look_up_walls`` of the parents loads them.
    """
    for name in fields.values():
        field: Any = type(row)._meta.get_field(name)
        pk = getattr(row, field.attname)
        if pk is None:
            continue
        if _walled(user, field.related_model, [pk], action)[0]:
            return True
    return False

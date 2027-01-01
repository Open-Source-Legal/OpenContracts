"""Ethical walls at the authorization choke points.

A wall (``walls.models.Wall``) takes access away and overrides every other
rule here: creator, public flag, direct grant, group grant. Nothing in this
module does anything unless ``WALLS_ENFORCE_WALLS`` is on; with it off no
query changes and no query is added. With it on, one short query finds out what
walls take away from the user (:func:`_taken_away`). Where that is nothing, the
queries stay as they are too.

``policies`` asks about the wall around the row itself, for every model and action.
``standard.authorized`` and ``standard.can_access`` call in here for what a rule asks about
parents, so every rule built on them inherits walls. Two kinds of rule need more:

* a rule that lets membership of a readable corpus stand in for READ on the
  document starts from ``corpuses.covered_paths``, which applies the wall
  around a single document;
* a rule that lets someone in for a reason of its own ("the user wrote it",
  "the user moderates it") adds :func:`scope_fence` or :func:`scope_walled`.

What else a wall covers is in ``wall_cover.py``. See ``docs/permissioning/ethical_walls.md``.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.db.models import Model, Q, QuerySet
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


def _taken_away(user: Any) -> frozenset[str | None] | None:
    """Codenames of the permissions that some wall takes from ``user`` somewhere.

    ``None`` in the set stands for a wall that takes all of them. A screen counts for
    the people on it, a restricted wall for everyone who is not.

    The answer is worth a query only where it is remembered, for a request or for one
    decision (``request_memo``). Without either, or inside an event loop, where a query
    fails, nobody asks. The result is then ``None``: any wall may count.
    """
    user = _whose(user)
    if not barriers.enforced_for(user):
        return frozenset()
    memo = request_memo("ethical walls of a user")
    key = _person(user)
    if key not in memo:
        if current_scope() is None or in_event_loop():
            return None
        walls = barriers.applicable_walls(user).order_by()
        names = walls.values_list("permissions__codename", flat=True)
        memo[key] = frozenset(names.distinct())
    return memo[key]


def _person(user: Any) -> tuple[bool, Any]:
    """A visitor can be on a screen, under the "Anonymous" account. Nobody cannot."""
    return user is None, getattr(user, "pk", None)


def walls_for(user: Any) -> list[int]:
    """The IDs of the walls in the way of ``user``. Numbers that are kept longer than a
    request hold for as long as these are the same."""
    user = _whose(user)
    if not barriers.enforced_for(user):
        return []
    return list(
        barriers.applicable_walls(user).order_by("pk").values_list("pk", flat=True)
    )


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
    everything.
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
        blocked = barriers.blocked_any_q(user, model, names)
        rows = without_tree_walk(model._base_manager.filter(pk__in=unknown))
        closed = set(rows.filter(blocked).values_list("pk", flat=True))
        memo.update({(*place, pk): pk in closed for pk in unknown})
    return [memo[*place, pk] for pk in pks]


def _closed(user: Any, model: type[Model], action: P) -> tuple[int, ...] | QuerySet:
    """The IDs of the ``model`` rows that a wall keeps ``user`` from.

    A request looks them up once, where every list and every rule used to repeat the
    subquery. More than ``MAX_WALLED_IDS`` stay a subquery, and so do those of a query
    that is built where nothing is remembered or no query can run.
    """
    user = _whose(user)
    names = _codenames(model, action)
    memo = request_memo("closed rows")
    # Permissions that no wall names share one answer, as in ``_walled``.
    named = names & (_taken_away(user) or names)
    key = (_person(user), model._meta.label_lower, named)
    if memo.get(key) is not None:
        return memo[key]
    blocked = barriers.blocked_any_q(user, model, names)
    rows = without_tree_walk(model._base_manager.filter(blocked)).values("pk")
    if key in memo or current_scope() is None or in_event_loop():
        return rows
    found = rows.order_by().values_list("pk", flat=True)[: MAX_WALLED_IDS + 1]
    memo[key] = ids = tuple(found)
    if len(ids) > MAX_WALLED_IDS:
        memo[key] = None
        return rows
    return ids


def _among(ids: tuple[int, ...] | QuerySet, lookup: str = "pk") -> Q:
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
    return _behind(list(walls.values_list("pk", flat=True)), model)


def _walls_on_reading(model: type[Model]) -> QuerySet:
    """The walls in force that take READ on ``model`` rows from somebody."""
    read = f"{VERBS[P.READ]}_{model._meta.model_name}"
    named = Q(permissions__isnull=True) | Q(permissions__codename=read)
    return Wall.objects.in_force().filter(named)


def _behind(walls: list[int], model: type[Model]) -> Q:
    """``Q`` matching the ``model`` rows that ``walls`` are around, or around a parent."""
    around = WallObject.objects.filter(
        wall__in=walls, content_type=get_content_type(model)
    )
    closed = Q(pk__in=list(around.values_list("object_pk", flat=True)))
    for parent, via in barriers.cascades_for(model) if walls else ():
        rows = parent._base_manager.filter(_behind(walls, parent))
        pks = without_tree_walk(rows).values("pk")
        closed |= via(pks) if callable(via) else Q(**{f"{via}__in": pks})
    return closed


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

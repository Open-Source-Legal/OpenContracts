"""Who may change a row, said once.

A ``Rule`` is put together from the parts below, with ``&``, ``|`` and ``~``. It answers in
two ways, and ``policies`` uses both:

* ``where`` is the condition for the rows that somebody may change, for a query;
* ``allows`` says it of one loaded row.

Each part has the two next to each other, so they cannot be about different things, and
neither can what is made of them. From the same parts follow what a page loads at once
(``paths``, ``prepare``), and which of its rows get the same answer (``facts``).

Every part asks about the action that is wanted, unless it names another. The wall around
the row itself is up to ``policies``, and so is READ: nobody changes what they cannot read.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from typing import Any, NamedTuple

from django.db.models import Model, Q

from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.types.enums import PermissionTypes as P

from . import ethical_walls
from .actions import ALL, components
from .parents import ON_ROW
from .roles import is_creator, owned_rows, owns, site_admin
from .standard import by_own_rights, has_own_rights, rows_by_own_rights

# An empty ``Q`` is every row. Django leaves it out of ``|``, where it has to win.
_EVERY = Q()
_NONE = Q(pk__in=[])


class Path(NamedTuple):
    """What a rule looks up for a row: the fields that lead there, and the actions that it
    asks about, besides the one that is wanted."""

    steps: tuple[str, ...]
    parents: Any
    actions: frozenset[P] = frozenset()


class Rule:
    def where(self, model: type[Model], user: Any, action: P) -> Q:
        """The condition for the ``model`` rows that ``user`` may do ``action`` to."""
        raise NotImplementedError

    def allows(self, user: Any, row: Any, action: P) -> bool:
        """``where`` for one loaded row."""
        raise NotImplementedError

    def facts(self) -> frozenset[str]:
        """The attributes of a row that ``allows`` goes by. ``pk`` if it is about the row."""
        return frozenset()

    def paths(self) -> Iterator[Path]:
        """What ``allows`` looks up."""
        return iter(())

    def prepare(self, rows: list[Any], user: Any) -> None:
        """Look up at once what ``allows`` would ask the database for each of ``rows``, and
        ``paths`` does not say."""

    def __and__(self, other: Rule) -> Rule:
        return _All(self, other)

    def __or__(self, other: Rule) -> Rule:
        return _Any(self, other)

    def __invert__(self) -> Rule:
        return _Not(self)


class _Made(Rule):
    """A rule that is made of others."""

    def __init__(self, *parts: Rule) -> None:
        self.parts = parts

    def facts(self) -> frozenset[str]:
        return frozenset[str]().union(*(part.facts() for part in self.parts))

    def paths(self) -> Iterator[Path]:
        for part in self.parts:
            yield from part.paths()

    def prepare(self, rows: list[Any], user: Any) -> None:
        for part in self.parts:
            part.prepare(rows, user)


class _All(_Made):
    def where(self, model: type[Model], user: Any, action: P) -> Q:
        found = Q()
        for part in self.parts:
            condition = part.where(model, user, action)
            if condition is _NONE:
                return _NONE
            found &= condition
        return found

    def allows(self, user: Any, row: Any, action: P) -> bool:
        return all(part.allows(user, row, action) for part in self.parts)


class _Any(_Made):
    def where(self, model: type[Model], user: Any, action: P) -> Q:
        found = None
        for part in self.parts:
            condition = part.where(model, user, action)
            if not condition:
                return _EVERY
            if condition is not _NONE:
                found = condition if found is None else found | condition
        return _NONE if found is None else found

    def allows(self, user: Any, row: Any, action: P) -> bool:
        return any(part.allows(user, row, action) for part in self.parts)


class _Not(_Made):
    def where(self, model: type[Model], user: Any, action: P) -> Q:
        condition = self.parts[0].where(model, user, action)
        if condition is _NONE:
            return _EVERY
        return ~condition if condition else _NONE

    def allows(self, user: Any, row: Any, action: P) -> bool:
        return not self.parts[0].allows(user, row, action)


class _Certain(Rule):
    """The same for every row: it goes by the person alone."""

    def __init__(self, about: Callable[[Any], bool]) -> None:
        self.about = about

    def where(self, model: type[Model], user: Any, action: P) -> Q:
        return _EVERY if self.about(user) else _NONE

    def allows(self, user: Any, row: Any, action: P) -> bool:
        return self.about(user)


NOBODY = _Certain(lambda user: False)
WHOEVER_READS_IT = _Certain(lambda user: True)
SIGNED_IN = _Certain(lambda user: user.is_authenticated)
ADMINISTRATOR = _Certain(site_admin)


class _Own(Rule):
    """The creator of the row, or a grant on it."""

    def where(self, model: type[Model], user: Any, action: P) -> Q:
        return by_own_rights(model, user, action)

    def allows(self, user: Any, row: Any, action: P) -> bool:
        return has_own_rights(user, row, action)

    def facts(self) -> frozenset[str]:
        return frozenset({"pk"})


OWN_RIGHTS = _Own()


class _Author(Rule):
    """Whoever made the row, and nobody by a grant."""

    def where(self, model: type[Model], user: Any, action: P) -> Q:
        return Q(creator_id=user.pk) if user.is_authenticated else _NONE

    def allows(self, user: Any, row: Any, action: P) -> bool:
        return is_creator(user, row)

    def facts(self) -> frozenset[str]:
        return frozenset({"creator_id"})


AUTHOR = _Author()


class _Following(Rule):
    """A part that goes by what the fields in ``path`` lead to."""

    def __init__(self, path: str, parents: Any = ON_ROW) -> None:
        self.path, self.parents = path, parents
        self.steps = tuple(path.split("__"))

    def follow(self, row: Any, steps: Iterable[str]) -> Any:
        for step in steps:
            if row is None:
                return None
            row = self.parents.one(row, step)
        return row


def _id_field(name: str) -> str:
    return f"{name}_id"


class Via(_Following):
    """Somebody with the rights to what ``path`` leads to: to do the same there, or
    ``right``. A row that leads nowhere is not open to anybody by this."""

    def __init__(
        self, path: str, right: P | None = None, parents: Any = ON_ROW
    ) -> None:
        super().__init__(path, parents)
        self.right = right

    def where(self, model: type[Model], user: Any, action: P) -> Q:
        target: Any = model
        for step in self.steps:
            target = target._meta.get_field(step).related_model
        rows = rows_by_own_rights(target, user, self.right or action)
        return Q(**{f"{self.path}__in": rows})

    def allows(self, user: Any, row: Any, action: P) -> bool:
        target = self.follow(row, self.steps)
        return target is not None and has_own_rights(user, target, self.right or action)

    def facts(self) -> frozenset[str]:
        return frozenset({_id_field(self.steps[0])})

    def paths(self) -> Iterator[Path]:
        rights = frozenset() if self.right is None else frozenset({self.right})
        yield Path(self.steps, self.parents, rights)


class Without(_Following):
    """Rows whose ``path`` leads nowhere: a badge of no corpus."""

    def where(self, model: type[Model], user: Any, action: P) -> Q:
        return Q(**{f"{self.path}__isnull": True})

    def allows(self, user: Any, row: Any, action: P) -> bool:
        *steps, last = self.steps
        parent = self.follow(row, steps)
        return parent is None or getattr(parent, _id_field(last)) is None

    def facts(self) -> frozenset[str]:
        return frozenset({_id_field(self.steps[0])})

    def paths(self) -> Iterator[Path]:
        if len(self.steps) > 1:
            yield Path(self.steps[:-1], self.parents)


class Where(_Following):
    """Rows with this value in a field, or in one of what they belong to."""

    def __init__(self, path: str, value: Any, parents: Any = ON_ROW) -> None:
        super().__init__(path, parents)
        self.value = value

    def where(self, model: type[Model], user: Any, action: P) -> Q:
        return Q(**{self.path: self.value})

    def allows(self, user: Any, row: Any, action: P) -> bool:
        *steps, last = self.steps
        parent = self.follow(row, steps)
        return parent is not None and getattr(parent, last) == self.value

    def facts(self) -> frozenset[str]:
        first, *more = self.steps
        return frozenset({_id_field(first) if more else first})

    def paths(self) -> Iterator[Path]:
        if len(self.steps) > 1:
            yield Path(self.steps[:-1], self.parents)


def via_any(path: str, right: P | None = None, parents: Any = ON_ROW) -> Rule:
    """``Via``, for a field that may be empty and then asks for nothing."""
    return Without(path, parents) | Via(path, right, parents)


class Unwalled(Rule):
    """No wall around what these fields lead to, for the action. Where the rights to them
    do not count, as for an author."""

    def __init__(self, **fields: str) -> None:
        self.fields = fields

    def where(self, model: type[Model], user: Any, action: P) -> Q:
        return ethical_walls.scope_fence(user, action, **self.fields)

    def allows(self, user: Any, row: Any, action: P) -> bool:
        return not ethical_walls.scope_walled(user, row, action, **self.fields)

    def facts(self) -> frozenset[str]:
        return frozenset(map(_id_field, self.fields.values()))


class OwnerOf(_Following):
    """Whoever made what ``path`` leads to, for what stays with that person
    (``roles.py::owned_rows``)."""

    def __init__(self, path: str, right: P, parents: Any = ON_ROW) -> None:
        super().__init__(path, parents)
        self.right = right

    def where(self, model: type[Model], user: Any, action: P) -> Q:
        target: Any = model._meta.get_field(self.path).related_model
        rows = without_tree_walk(target.objects.all())
        return Q(**{f"{self.path}__in": owned_rows(rows, user, self.right)})

    def allows(self, user: Any, row: Any, action: P) -> bool:
        target = self.follow(row, self.steps)
        return target is not None and owns(user, target, self.right, attempt=False)

    def facts(self) -> frozenset[str]:
        return frozenset({_id_field(self.path)})

    def paths(self) -> Iterator[Path]:
        yield Path(self.steps, self.parents, frozenset({self.right}))


class For(_Made):
    """``rule`` for these actions, and ``otherwise`` for all others."""

    def __init__(self, actions: Iterable[P], rule: Rule, otherwise: Rule) -> None:
        super().__init__(rule, otherwise)
        self.actions = frozenset(actions)

    def _for(self, action: P) -> Rule:
        return self.parts[0 if action in self.actions else 1]

    def where(self, model: type[Model], user: Any, action: P) -> Q:
        return self._for(action).where(model, user, action)

    def allows(self, user: Any, row: Any, action: P) -> bool:
        return self._for(action).allows(user, row, action)


class EachOf(_Made):
    """A bundle such as CRUD takes every action in it. For a rule with a ``For``, which
    would take the bundle for an action of its own.

    ``actions`` are all that there are for the model. Nobody may do another one.
    """

    def __init__(self, rule: Rule, actions: frozenset[P] = ALL) -> None:
        super().__init__(rule)
        self.actions = actions

    def _single(self, action: P) -> list[P] | None:
        wanted = components(action, all_actions=self.actions)
        if not wanted <= self.actions:
            return None
        # Any other action takes READ as well.
        return sorted(wanted - {P.READ} or wanted)

    def where(self, model: type[Model], user: Any, action: P) -> Q:
        single = self._single(action)
        if single is None:
            return _NONE
        found = Q()
        for each in single:
            condition = self.parts[0].where(model, user, each)
            if condition is _NONE:
                return _NONE
            found &= condition
        return found

    def allows(self, user: Any, row: Any, action: P) -> bool:
        single = self._single(action)
        return single is not None and all(
            self.parts[0].allows(user, row, each) for each in single
        )

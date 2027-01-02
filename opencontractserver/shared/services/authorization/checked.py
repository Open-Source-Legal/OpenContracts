"""Rows that a service has chosen for somebody, so that nobody has to ask again.

The hook of a GraphQL type filters the rows that it is given, whoever found them. A service
that answers for a document or a corpus as a whole has asked already, and by a rule that
the hook does not know: it cannot tell which corpus a shared row is looked at in. It marks
the rows for that person. Whatever narrows them further keeps the mark, and whatever adds
rows loses it.
"""

from typing import Any, NamedTuple

from django.core.exceptions import FullResultSet
from django.db.models import BooleanField, Expression, QuerySet
from django.db.models.sql.where import AND


class Person(NamedTuple):
    """Somebody, to compare with another. Visitors are all the same."""

    signed_in: bool
    pk: Any

    @classmethod
    def of(cls, user: Any) -> "Person":
        signed_in = bool(getattr(user, "is_authenticated", False))
        return cls(signed_in, getattr(user, "pk", None))

    def is_(self, user: Any) -> bool:
        return self == Person.of(user)


class _CheckedFor(Expression):
    """A condition that is true for every row, and says who the rows were checked for.

    It stands next to the other conditions of the query. Filters and slices keep it there.
    After ``|`` or in a union it is no longer a condition for all rows.
    """

    def __init__(self, somebody: Person, current: bool) -> None:
        super().__init__(output_field=BooleanField())
        self.somebody = somebody
        self.current = current

    def as_sql(self, compiler: Any, connection: Any) -> Any:
        raise FullResultSet

    def get_group_by_cols(self) -> list[Any]:
        return []


def checked(rows: QuerySet, user: Any, *, current: bool = True) -> QuerySet:
    """``rows``, all of which ``user`` may read where they are shown.

    With ``current=False``, READ on a row by itself is another question: they may be about
    an earlier version of a document, which is shown with its annotations.
    """
    marked = rows.all()
    marked.query.where.add(_CheckedFor(Person.of(user), current), AND)
    return marked


def is_checked(rows: Any, user: Any) -> bool:
    mark = _mark(rows)
    return mark is not None and mark.somebody.is_(user)


def readable_by(rows: Any) -> Person | None:
    """Who holds READ on each of ``rows``, as far as a service has said so."""
    mark = _mark(rows)
    return mark.somebody if mark is not None and mark.current else None


def _mark(rows: Any) -> _CheckedFor | None:
    query = getattr(rows, "query", None)
    if query is None or query.combinator or query.where.connector != AND:
        return None
    marks = [each for each in query.where.children if isinstance(each, _CheckedFor)]
    return marks[-1] if marks else None

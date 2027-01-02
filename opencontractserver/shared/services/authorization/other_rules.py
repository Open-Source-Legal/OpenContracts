"""Rules that are not in the policy table, for ``explain_access`` to report.

Most rules about a kind of row are its policy. Some things take more, or are for somebody
else: who starts an extract in a corpus, say. Those of this package are listed in
``explain.py``. An app service adds its own here, next to the rule.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from typing import Any, NamedTuple


class OtherRule(NamedTuple):
    """What someone may do to a row by a rule that is not among ``POLICIES``."""

    what: str
    decided_by: str
    holds: Callable[[Any, Any], Any]


# By the label of the model, because most services load after the models.
SERVICE_RULES: defaultdict[str, list[OtherRule]] = defaultdict(list)


def also_decides(
    model: str, what: str, decided_by: str, holds: Callable[[Any, Any], Any]
) -> None:
    """Have ``explain_access`` say whether somebody may do ``what`` to a row of ``model``.

    ``model`` is a label like ``corpuses.Corpus``. ``decided_by`` is where to find the rule,
    as ``app/services/file.py::name``, and ``holds(user, row)`` its answer. Nothing that it
    refuses is recorded.
    """
    SERVICE_RULES[model].append(OtherRule(what, decided_by, holds))

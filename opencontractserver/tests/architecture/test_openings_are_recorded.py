"""Whoever tells the audit trail what somebody did not find tells it what they did.

``authorization.not_found`` and ``opened`` are the two ends of one lookup. Code that uses
``BaseService.get_or_none``, ``is_readable`` or ``find`` has both.
"""

import pytest

from opencontractserver.shared.architecture_audit import (
    GRAPHQL_DIR,
    iter_production_modules,
    one_sided_lookups,
)

ROOT = GRAPHQL_DIR.parents[1]
_SERVER = "opencontractserver"
ONE_SIDED = {
    # They look for something that leaves no entry when it is opened.
    "config/graphql/research_queries.py::_resolve_Query_research_report_by_slug",
    "config/graphql/conversation_queries.py::_resolve_Query_chat_messages",
    f"{_SERVER}/corpuses/services/artifact_service.py::get_by_slug",
    f"{_SERVER}/corpuses/services/corpus_groups.py::get_group_by_ref",
    # A change. It shows nothing of the document.
    f"{_SERVER}/corpuses/services/lifecycle.py::restore_document",
    # Says that the corpus is right for the document, for ``_context``, which calls both.
    f"{_SERVER}/documents/readiness_views.py::_corpus",
    # What a tool may not touch. The tool itself looks up what it may.
    f"{_SERVER}/llms/tools/pydantic_ai_tools.py::_record_target",
    # These are the two.
    f"{_SERVER}/shared/services/base.py::none_of",
    f"{_SERVER}/shared/services/authorization/__init__.py::not_found",
    f"{_SERVER}/shared/services/authorization/__init__.py::refused",
}


def test_each_lookup_records_both_ends():
    found = {
        f"{path.relative_to(ROOT).as_posix()}::{function}": line
        for path in iter_production_modules()
        for line, function in one_sided_lookups(path.read_text(encoding="utf-8"))
    }
    new = [f"{where}:{found[where]}" for where in found.keys() - ONE_SIDED]
    assert not new, f"Call authorization.opened if the row is there: {sorted(new)}"
    gone = ONE_SIDED - found.keys()
    assert not gone, f"Take these out of the list: {sorted(gone)}"


@pytest.mark.parametrize(
    "body, expected",
    [
        ("not_found(user, Corpus, pk)", True),
        ("BaseService.none_of(rows, user)", True),
        ("not_found(user, Corpus, pk); opened(user, Corpus, pk)", False),
        ("(opened if row else not_found)(user, Corpus, pk)", False),
        ("opened(user, Corpus, pk)", False),
        ("raise ValueError(not_found)", False),  # A message with this name.
    ],
)
def test_the_guard_sees(body, expected):
    assert bool(list(one_sided_lookups(f"def find():\n    {body}"))) is expected

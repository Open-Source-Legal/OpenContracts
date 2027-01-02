"""What somebody asks for by ID is looked up where the audit trail sees a refusal.

This finds lookups that are written as one chain of calls (``unseen_lookups``). One that
is spread over several statements gets past it.
"""

import pytest

from opencontractserver.shared.architecture_audit import (
    GRAPHQL_DIR,
    iter_authorization_consumers,
    unseen_lookups,
)

ROOT = GRAPHQL_DIR.parents[1]
SEEN_OR_NOT_ASKED_FOR = {
    # They call ``BaseService.not_found`` themselves, because an address is no ID.
    "config/graphql/research_queries.py::_resolve_Query_research_report_by_slug",
    "opencontractserver/corpuses/services/artifact_service.py::get_by_slug",
    # Always as a visitor, who leaves no entry.
    "config/graphql/og_metadata_queries.py"
    "::_resolve_Query_og_document_in_corpus_metadata",
    # The second try for a document that ``get_or_none`` did not find.
    "opencontractserver/corpuses/services/folder_documents.py::move_document_to_folder_by_id",
    # A job that an event started. Nobody asked for the thread.
    "opencontractserver/corpuses/services/action_rules.py::thread_in_scope",
    # Checks a row again that the caller has already, or one that it points at.
    "config/graphql/document_types.py::_assert_user_can_read",
    "config/graphql/document_types.py::_resolve_DocumentType_has_version_history",
    "opencontractserver/llms/tools/delegation_tools.py::build_delegation_tool",
    "opencontractserver/users/services/exports.py::get_document_context",
}


def test_lookups_by_id_go_through_the_service():
    found = {
        f"{path.relative_to(ROOT).as_posix()}::{function}": line
        for path in iter_authorization_consumers()
        for line, function in unseen_lookups(path.read_text(encoding="utf-8"))
    }
    new = [f"{where}:{found[where]}" for where in found.keys() - SEEN_OR_NOT_ASKED_FOR]
    assert not new, (
        "Use BaseService.get_or_none, is_readable or find, so that the audit trail has "
        f"what was refused: {sorted(new)}"
    )
    gone = SEEN_OR_NOT_ASKED_FOR - found.keys()
    assert not gone, f"Take these out of the list: {sorted(gone)}"


@pytest.mark.parametrize(
    "source, expected",
    [
        ("BaseService.filter_visible(Corpus, user).filter(pk=pk).first()", True),
        ("BaseService.filter_visible(Corpus, user).filter(id=pk).exists()", True),
        ("cls.filter_visible(Corpus, user).get(pk=pk)", True),
        ("BaseService.filter_visible(Corpus, user).filter(slug=slug).first()", True),
        ("BaseService.get_or_none(Corpus, pk, user)", False),
        ("BaseService.find(BaseService.filter_visible(Note, user), pk, user)", False),
        ("BaseService.filter_visible(Corpus, user).filter(pk__in=pks).exists()", False),
        ("BaseService.filter_visible(Corpus, user).first()", False),
        ("Corpus.objects.filter(pk=pk).first()", False),  # Another guard.
    ],
)
def test_the_guard_sees(source, expected):
    assert bool(list(unseen_lookups(source))) is expected

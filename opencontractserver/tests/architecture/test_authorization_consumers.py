"""Prevent user-facing code from growing new access policies."""

from collections import Counter

import pytest

from opencontractserver.shared.architecture_audit import (
    GRAPHQL_DIR,
    inline_authorization,
    iter_authorization_consumers,
    iter_request_modules,
    lookups_without_policy,
)

# Fetched by id and checked in the lines that follow, by a rule that needs the
# row. Take an entry out when the lookup goes. Do not add one: use
# ``BaseService.get_or_none``, ``roles.owned_rows`` or a named policy.
CHECKED_AFTER_LOOKUP = {
    "config/graphql/badge_mutations.py": {"UserBadge by id": 1},
    "config/graphql/conversation_queries.py": {
        "Corpus by id": 1,
        "ModerationAction by id": 1,
    },
    "config/graphql/corpus_folder_mutations.py": {"CorpusFolder by id": 3},
    "config/graphql/corpus_mutations.py": {"Corpus by id": 1},
    "config/graphql/extract_mutations.py": {"Document by id": 2},
    "config/graphql/moderation_mutations.py": {"ModerationAction by id": 1},
    "config/graphql/serializers.py": {"Annotation by id": 1},
    "config/websocket/consumers/unified_agent_conversation.py": {
        "Conversation by id": 1,
        "Corpus by id": 1,
    },
    "opencontractserver/analyzer/views.py": {"Analysis by id": 1},
    "opencontractserver/mcp/formatters.py": {"Document by id": 1},
}


def test_authorization_stays_in_services():
    paths = list(iter_authorization_consumers())
    assert {
        "agent_factory.py",
        "document_queries.py",
        "doc_tasks.py",
        "export_v2.py",
        "readiness_views.py",
        "unified_agent_conversation.py",
    }.issubset({path.name for path in paths})
    hits = [
        (str(path), line, name)
        for path in paths
        for line, name in inline_authorization(path.read_text(encoding="utf-8"))
    ]
    assert not hits, f"Use BaseService or a named domain policy instead: {hits}"


@pytest.mark.parametrize(
    "source",
    [
        "from guardian.shortcuts import get_objects_for_user as permitted",
        "import guardian.shortcuts as g",
        "from walls.shortcuts import get_objects_for_user as permitted",
        "import walls.barriers as b",
        "from app.models import CorpusUserObjectPermission as Table",
        "await sync_to_async(row.user_can)(user, action)",
        "Doc.objects.visible_to_user(user)",
        "if getattr(user, 'is_superuser', False): pass",
        "if row.creator_id == info.context.user.pk: pass",
    ],
)
def test_guard_catches_bypasses(source):
    assert list(inline_authorization(source))


def test_requests_do_not_fetch_rows_by_creator_or_id_alone():
    root = GRAPHQL_DIR.parents[1]
    found = {}
    for path in iter_request_modules():
        hits = Counter(
            what for _, what in lookups_without_policy(path.read_text(encoding="utf-8"))
        )
        if hits:
            found[path.relative_to(root).as_posix()] = dict(hits)
    assert found == CHECKED_AFTER_LOOKUP


@pytest.mark.parametrize(
    "source, expected",
    [
        ("Corpus.objects.get(pk=pk, creator=user)", "Corpus by creator"),
        ("Corpus.objects.filter(creator_id=user.pk).first()", "Corpus by creator"),
        ("await Document.objects.aget(id=pk)", "Document by id"),
        ("Note.objects.select_related('corpus').get(pk=pk)", "Note by id"),
        ("Note.all_objects.filter(pk=pk).first()", "Note by id"),
        ("Corpus.objects.filter(readable(Corpus, user)).get(pk=pk)", None),
        ("CorpusFolder.objects.get(pk=pk, corpus=corpus)", None),
        ("MessageVote.objects.filter(message=message, creator=user)", None),
        ("rows.filter(creator=user)", None),
    ],
)
def test_lookup_guard(source, expected):
    assert {what for _, what in lookups_without_policy(source)} == (
        {expected} if expected else set()
    )

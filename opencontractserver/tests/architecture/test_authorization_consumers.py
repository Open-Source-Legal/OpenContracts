"""Prevent user-facing code from growing new access policies."""

import pytest

from opencontractserver.shared.architecture_audit import (
    inline_authorization,
    iter_authorization_consumers,
)


def test_authorization_stays_in_services():
    paths = list(iter_authorization_consumers())
    assert {
        "agent_factory.py",
        "document_queries.py",
        "doc_tasks.py",
        "readiness_views.py",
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

"""Vector stores rank rows. They never decide who may see them."""

import pytest

from opencontractserver.shared.architecture_audit import (
    VECTOR_STORE_DIR,
    inline_retrieval_rules,
)


def test_vector_stores_hold_no_permission_rules():
    paths = sorted(VECTOR_STORE_DIR.glob("*.py"))
    assert "core_vector_stores.py" in {path.name for path in paths}
    hits = [
        (path.name, line, what)
        for path in paths
        for line, what in inline_retrieval_rules(path.read_text(encoding="utf-8"))
    ]
    assert not hits, (
        "Start from BaseService.filter_retrievable (or the store's "
        "_retrievable), or BaseService.filter_visible for discussions, and "
        f"only narrow it: {hits}"
    )


@pytest.mark.parametrize(
    "source",
    [
        "Annotation.objects.filter(document_id=pk)",
        "Document.objects.get(pk=pk)",
        "ChatMessage.objects.filter(conversation__in=visible)",
        "rows.filter(Q(structural=True) | Q(creator_id=user_id))",
        "rows.filter(is_public=True)",
    ],
)
def test_guard_catches_a_hand_written_rule(source):
    assert list(inline_retrieval_rules(source))


@pytest.mark.parametrize(
    "source",
    [
        "self._retrievable(Annotation).filter(raw_text__icontains=text)",
        "model.objects.none()",
        "{'creator_id': row.creator_id, 'is_public': row.is_public}",
    ],
)
def test_guard_allows_narrowing_the_scope(source):
    assert not list(inline_retrieval_rules(source))

"""A GraphQL mutation reads its arguments, calls a service and words the answer.

Whether somebody may do it is up to the service, where MCP, agents and tasks ask as well.
"""

from pathlib import Path

import pytest

from opencontractserver.shared.architecture_audit import (
    GRAPHQL_DIR,
    access_decisions,
    iter_graphql_modules,
)
from opencontractserver.tests.architecture.listed import assert_only

# ``serializers.py`` checks what the mutations write, and ``core/mutations.py`` runs some.
_BESIDES = ("core/mutations.py", "serializers.py")


def _mutation_modules() -> list[Path]:
    """Whatever has mutations to offer, and what these share."""
    offering = [
        path
        for path in iter_graphql_modules()
        if "\nMUTATION_FIELDS" in path.read_text(encoding="utf-8")
    ]
    return [*offering, *(GRAPHQL_DIR / name for name in _BESIDES)]


def test_no_mutation_decides_about_access():
    modules = _mutation_modules()
    assert len(modules) > 20
    assert_only(
        {},
        modules,
        access_decisions,
        "Put the question into the method of the service that does the work, and return "
        "a ServiceResult",
    )


@pytest.mark.parametrize(
    "body, found",
    [
        ("BaseService.get_or_none(Corpus, pk, user)", ["get_or_none"]),
        ("CorpusService.filter_visible(Corpus, user)", ["filter_visible"]),
        ("corpus.user_can(user, P.UPDATE)", ["user_can"]),
        ("owns(user, corpus, P.UPDATE)", ["owns"]),
        ("user.is_superuser", ["is_superuser"]),
        ("CorpusService.update(user, pk, title=title)", []),
    ],
)
def test_the_guard_sees(body, found):
    source = (
        "from opencontractserver.shared.services.authorization.roles import owns\n"
        f"def mutate(user, pk):\n    {body}"
    )
    assert [what for _, _, what in access_decisions(source)] == found

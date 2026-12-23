"""Access rules live in ``authorization/policies.py``, not in managers or models."""

import ast
from pathlib import Path

import opencontractserver

ROOT = Path(opencontractserver.__file__).parent
METHODS = {"visible_to_user", "user_can"}
# The only classes that may define the two methods. Each hands over to the policy,
# or, like the document manager, adds what to load for the rows it gets back.
OWNERS = {
    ("shared/Managers.py", "BaseVisibilityManager"),
    ("shared/Managers.py", "DocumentManager"),
    ("shared/QuerySets.py", "PermissionQuerySet"),
    ("shared/QuerySets.py", "PermissionedTreeQuerySet"),
    ("shared/user_can_mixin.py", "InstanceUserCanMixin"),
    ("shared/user_can_mixin.py", "UserCanMixin"),
    ("types/protocols.py", "PermissionedQueryManagerProtocol"),
    ("users/models.py", "UserProfileManager"),
    # Typing only.
    ("corpuses/managers.py", "CorpusActionExecutionManager"),
    # A service. It adds options to the citation rules in ``links.py``.
    ("enrichment/services/corpus_reference_service.py", "CorpusReferenceService"),
}


def definitions(source):
    """The classes in ``source`` that define one of the two methods."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ClassDef):
            for item in ast.walk(node):
                if isinstance(item, ast.FunctionDef) and item.name in METHODS:
                    yield node.name
                    break


def test_only_the_shared_classes_answer_access_questions():
    found = {
        (path.relative_to(ROOT).as_posix(), name)
        for path in ROOT.rglob("*.py")
        if not {"tests", "migrations"} & set(path.relative_to(ROOT).parts)
        for name in definitions(path.read_text(encoding="utf-8"))
    }
    assert found == OWNERS, (
        "Give the model an entry in shared/services/authorization/policies.py "
        f"instead of its own method: {sorted(found ^ OWNERS)}"
    )


def test_guard_sees_a_rule_on_a_manager():
    source = "class M(Manager):\n    def user_can(self, user, row, action): ...\n"
    assert list(definitions(source)) == ["M"]

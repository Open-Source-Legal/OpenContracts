"""What access checks remember for a request is kept, and forgotten, in one place."""

import ast

import pytest
from strawberry.types import get_object_definition

from config.graphql.core.mutations import ForgetAccess
from config.graphql.schema import Mutation
from opencontractserver.shared.architecture_audit import (
    GRAPHQL_DIR,
    iter_production_modules,
)

NAMES = {"request", "context", "req", "ctx"}

# What a request may carry besides, because it is no answer of an access check.
NOT_ABOUT_ACCESS = {
    # Who is asking, and how they signed in.
    "_dont_enforce_csrf_checks",
    "_jwt_token_auth",
    "automation_credential_management",
    "jwt_refresh_token",
    "jwt_token",
    "user",
    # About the answer.
    "_file_url_cache",
    "_node_type_hint",
    "csp_nonce",
    "limited",
}
ELSEWHERE = {
    # Here a request or context is not the one being answered.
    "config/graphql/automation.py",
    "opencontractserver/pipeline/base/base_authority_source_provider.py",
    "opencontractserver/shared/refusals.py",
    "opencontractserver/utils/safe_http.py",
    # The memos themselves.
    "opencontractserver/shared/request_memo.py",
    # Object grants, which expire by themselves (``PermissionQueryOptimizer``).
    "opencontractserver/utils/permission_optimizer.py",
}

ACCESS_CHECKS = {
    "opencontractserver/documents/document_service.py",
    "opencontractserver/shared/Managers.py",
    "opencontractserver/shared/QuerySets.py",
    "opencontractserver/shared/grant_cache.py",
    "opencontractserver/shared/user_can_mixin.py",
    "opencontractserver/utils/permission_optimizer.py",
    "opencontractserver/utils/permissioning.py",
}
NOT_THE_HTTP_REQUEST = {
    # What somebody asked an authority source for.
    "opencontractserver/enrichment/services/authority_discovery_service.py",
}


def _is_request(node):
    name = getattr(node, "attr", None) or getattr(node, "id", None)
    return isinstance(node, (ast.Attribute, ast.Name)) and name in NAMES


def attributes_put_on_requests(source):
    """Names of the attributes, ``None`` for one that is computed."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
            if _is_request(node.value):
                yield node.lineno, node.attr
        elif isinstance(node, ast.Attribute) and node.attr == "__dict__":
            if _is_request(node.value):
                yield node.lineno, None
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in {"setattr", "vars"} and _is_request(node.args[0]):
                name = node.args[1] if len(node.args) > 1 else None
                yield node.lineno, getattr(name, "value", None)


def private_memos(source):
    return [
        (line, name)
        for line, name in attributes_put_on_requests(source)
        if name not in NOT_ABOUT_ACCESS
    ]


def test_nobody_keeps_a_memo_of_their_own():
    root = GRAPHQL_DIR.parents[1]
    hits = {
        where: found
        for path in iter_production_modules()
        for where in (path.relative_to(root).as_posix(),)
        if where not in ELSEWHERE
        and (found := private_memos(path.read_text(encoding="utf-8")))
    }
    assert not hits, f"Use request_memo.request_memo: {hits}"


@pytest.mark.parametrize(
    "source",
    [
        "request._answers = {}",
        "info.context.permission_annotations = {}",
        "setattr(info.context, 'permission_annotations', {})",
        "info.context._answers = {}",
        "setattr(request, key, answers)",
        "vars(request).setdefault('_answers', {})",
        "info.context.__dict__.setdefault('_answers', {})",
    ],
)
def test_the_guard_sees(source):
    assert private_memos(source)


def takes_a_request(source):
    """Functions with a parameter that says for whom to remember answers."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = node.args
            named = {arg.arg for arg in args.posonlyargs + args.args + args.kwonlyargs}
            if named & {"request", "context"}:
                yield node.lineno, node.name


def test_nobody_is_handed_a_request_to_remember_things_for():
    """Services and access checks find it themselves (``current_scope``)."""
    root = GRAPHQL_DIR.parents[1]
    hits = {
        where: found
        for path in iter_production_modules()
        for where in (path.relative_to(root).as_posix(),)
        if where not in NOT_THE_HTTP_REQUEST
        and ("/services/" in where or where in ACCESS_CHECKS)
        and (found := list(takes_a_request(path.read_text(encoding="utf-8"))))
    }
    assert not hits, f"Leave the parameter out: {hits}"


@pytest.mark.parametrize(
    "source",
    [
        "def get(user, *, request=None): ...",
        "def get(user, context=None): ...",
        "async def get(user, request, /): ...",
    ],
)
def test_the_guard_sees_parameters(source):
    assert list(takes_a_request(source))


def test_every_mutation_forgets():
    fields = get_object_definition(Mutation, strict=True).fields
    assert fields
    for field in fields:
        assert any(
            isinstance(item, ForgetAccess) for item in field.extensions
        ), field.python_name

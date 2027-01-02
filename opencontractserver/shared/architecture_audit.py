"""Architecture invariants for ``config/graphql/`` (Phase 6 — issue #1720).

Single source of truth for the rule "no config/graphql/ file may inline
``visible_to_user`` / ``user_can``".
Imported by two enforcement layers that share this exact same scanner:

- ``opencontractserver/tests/architecture/test_graphql_service_layer.py`` —
  pytest invariant that fires in CI.
- ``opencontractserver/shared/checks.py`` — Django system check that fires
  on every management command (``runserver``, ``migrate``, ``shell``,
  ``test``, ...) and blocks startup on any violation.

This module is pure Python — no Django imports — so it is safe to import
from anywhere, including from inside ``AppConfig.ready()``.
"""

from __future__ import annotations

import ast
import re
from collections import defaultdict
from collections.abc import Collection, Iterator, Mapping
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType

from opencontractserver.constants.tools import TOOL_ACTOR_IDENTITY_PARAMS

# Identifiers that consumer code MUST NOT reach into directly. They are the
# Tier-0 authorization primitives; the public entry point for any
# user-context caller is the service layer.
#
# E001 checks GraphQL at startup. The wider transport audit runs in CI so
# workers and Django startup never have to load or parse unrelated packages.
FORBIDDEN_NAMES: frozenset[str] = frozenset({"visible_to_user", "user_can"})

# Top-level packages whose APIs read or write object permissions directly.
# ``walls`` is the first-party library in use; ``guardian`` is what it replaced
# and stays listed so a reintroduction is caught too.
OBJECT_PERMISSION_LIBRARIES: frozenset[str] = frozenset({"walls", "guardian"})

# Files in ``config/graphql/`` that are permitted to retain the forbidden
# identifiers. Each entry MUST carry a comment explaining why; the
# allowlist is NOT a place to park "I'll migrate later" debt — and it is
# NOT a place to park future real-code drift either. The allowlist is
# currently empty: ``filters.py`` no longer needs an entry because its
# only remaining references are comments, which the AST scanner already
# ignores (and leaving it allowlisted would silently permit a future
# inline reintroduction).
ALLOWED_FILES: frozenset[str] = frozenset()

# ``config/graphql`` lives at ``<repo-root>/config/graphql``. This file
# lives at ``<repo-root>/opencontractserver/shared/architecture_audit.py``,
# so ``parents[2]`` resolves to the repo root.
GRAPHQL_DIR: Path = Path(__file__).resolve().parents[2] / "config" / "graphql"


def iter_graphql_modules() -> list[Path]:
    """Return every ``.py`` file under ``config/graphql/`` (recursively).

    Uses ``rglob`` so resolver logic in subpackages (e.g.
    ``config/graphql/core/``) is scanned too —
    a non-recursive ``glob('*.py')`` would silently exempt those files and
    let a future inline Tier-0 reference slip through.

    Skips ``__init__.py`` (which never contains resolver logic). Returns
    an empty list if the directory does not exist — keeps the audit safe
    to call in unusual contexts (sdist installs, partial checkouts).
    """
    if not GRAPHQL_DIR.is_dir():
        return []
    return sorted(p for p in GRAPHQL_DIR.rglob("*.py") if p.name != "__init__.py")


def scan_forbidden(source: str) -> list[tuple[int, str]]:
    """Return ``(lineno, identifier)`` for each forbidden reference.

    Detects:
        - ``Model.objects.visible_to_user(...)``  → Attribute access
        - ``obj.user_can(...)`` / ``manager.user_can(...)``  → Attribute access
        - ``check = user_can``  → Name access
        - ``from opencontractserver... import visible_to_user``  → Import alias

    Comments and docstrings are intentionally ignored (the AST does not
    emit them as ``Attribute`` / ``Name`` / ``ImportFrom`` nodes).
    """
    tree = ast.parse(source)
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_NAMES:
            hits.append((node.lineno, node.attr))
        elif isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES:
            hits.append((node.lineno, node.id))
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in FORBIDDEN_NAMES:
                    hits.append((node.lineno, alias.name))
    return hits


def audit_graphql_modules() -> list[tuple[Path, int, str]]:
    """Scan every non-allowlisted graphql module; return one entry per hit.

    Returns ``(module_path, lineno, identifier)`` tuples. An empty list
    means the invariant holds: every consumer-side reference to the
    forbidden Tier-0 identifiers has been routed through the service
    layer.
    """
    hits: list[tuple[Path, int, str]] = []
    for module_path in iter_graphql_modules():
        if module_path.name in ALLOWED_FILES:
            continue
        try:
            source = module_path.read_text(encoding="utf-8")
        except OSError:
            # Unreadable file — treat as out-of-scope rather than failing
            # the entire check. Genuine file-system failures will surface
            # via other Django infrastructure (manage.py check, etc.).
            continue
        for lineno, name in scan_forbidden(source):
            hits.append((module_path, lineno, name))
    return hits


# ---------------------------------------------------------------------------
# Failure-message recipes
# ---------------------------------------------------------------------------
#
# When the audit fires, the dev hitting it probably has no prior context on
# the service-layer rule. The recipes below are the answer to "OK, now what
# do I type?" — one per forbidden identifier, copy-pasteable, no doc-link
# chase required for the 95% case.
#
# Keep these recipes byte-for-byte aligned with the "Migration Recipes"
# section in ``docs/architecture/query_permission_patterns.md`` — they are
# the same content in two surfaces (failure output + browsable docs).

_RECIPES: dict[str, str] = {
    "visible_to_user": (
        "Forbidden:\n"
        "  Model.objects.visible_to_user(user)\n"
        "  Model.objects.visible_to_user(user).get(pk=id)\n"
        "\n"
        "Use instead:\n"
        "  # listing visible rows (queryset, chainable)\n"
        "  BaseService.filter_visible(Model, user)\n"
        "\n"
        "  # IDOR-safe single-object fetch (returns None instead of raising;\n"
        "  # collapses not-found and permission-denied into one branch)\n"
        "  obj = BaseService.get_or_none(Model, pk, user)\n"
        "  if obj is None:\n"
        "      return MyMutation(ok=False, message='Not found')\n"
    ),
    "user_can": (
        "Forbidden:\n"
        "  obj.user_can(user, PermissionTypes.X)\n"
        "  Model.objects.user_can(user, obj, PermissionTypes.X)\n"
        "\n"
        "Use instead:\n"
        "  # fail-fast gate — returns '' on grant, error string on denial\n"
        "  error = BaseService.require_permission(obj, user, PermissionTypes.UPDATE)\n"
        "  if error:\n"
        "      return MyMutation(ok=False, message=error)\n"
        "\n"
        "  # boolean for UI-state fields (can_edit_summary, can_view_history,\n"
        "  # etc.) — returns True/False\n"
        "  has_perm = BaseService.user_has(obj, user, PermissionTypes.UPDATE)\n"
    ),
}

_REQUIRED_IMPORT = "from opencontractserver.shared.services.base import BaseService"

_DOCS_POINTER = (
    "Why this rule exists: CLAUDE.md rule 7 + Phase 6 of the service-layer "
    "centralization (issue #1720). The forbidden identifiers are Tier-0 "
    "authorization primitives; the public entry point for any user-context "
    "caller is the service layer.\n"
    "Full reference: docs/architecture/query_permission_patterns.md "
    "(section 'Migration Recipes' has the same per-identifier playbook in "
    "Markdown form, plus the per-app service catalogue)."
)


def format_violation(module_path: Path, lineno: int, name: str) -> tuple[str, str]:
    """Return ``(short_message, hint_with_recipe)`` for one audit hit.

    Both enforcement surfaces (pytest fail message, Django ``Error``
    hint) call this so they stay byte-identical.

    ``short_message`` is one line — suitable for the headline ``msg=``
    of a Django ``Error`` or the leading line of a ``pytest.fail`` blob.
    ``hint_with_recipe`` is a multi-line block containing the
    copy-pasteable fix for ``name`` plus the required import plus a
    pointer to the docs.
    """
    short = (
        f"{module_path.name}:{lineno} uses Tier-0 permission primitive "
        f"`{name}` directly — config/graphql/ must reach models through "
        f"the service layer."
    )
    recipe = _RECIPES.get(
        name,
        # Should never happen — the AST scanner only emits identifiers
        # from FORBIDDEN_NAMES, every entry of which has a recipe. If a
        # future contributor adds a new forbidden name without a recipe
        # this fallback still gives the reader something usable.
        f"Forbidden identifier ``{name}``. Replace with the corresponding "
        f"BaseService helper (get_or_none / filter_visible / "
        f"require_permission / user_has) or a dedicated per-app service "
        f"method.\n",
    )
    hint = (
        "How to fix:\n"
        f"{recipe}\n"
        f"Required import: {_REQUIRED_IMPORT}\n"
        "Checks share what they look up with the HTTP request being answered, "
        "without being told.\n"
        "\n"
        f"{_DOCS_POINTER}"
    )
    return short, hint


# These read and write the grant tables for everybody else.
GRANT_MODULES: frozenset[str] = frozenset({"permissioning.py"})


def iter_authorization_consumers():
    """Every module that has to ask for access, instead of deciding about it.

    Left out are ``shared``, where the answer comes from, the grant tables in the
    models, the admin site, and commands, which run for an operator.
    """
    yield from iter_graphql_modules()
    root = GRAPHQL_DIR.parents[1]
    yield from (root / "config/websocket").rglob("*.py")
    for path in _server_modules():
        parts = path.relative_to(root / "opencontractserver").parts
        if (
            parts[0] != "shared"
            and "management" not in parts
            and path.name not in {"models.py", "admin.py", *GRANT_MODULES}
        ):
            yield path


def iter_jobs_and_tools():
    """What works for a user in the background: tasks, agents, their tools, helpers."""
    requests = set(iter_request_modules())
    for path in _server_modules():
        parts = path.relative_to(GRAPHQL_DIR.parents[1] / "opencontractserver").parts
        if (
            parts[0] in {"llms", "discovery", "tasks", "utils"}
            or path.stem.endswith("tasks")
        ) and not ("services" in parts or path in requests):
            yield path


def iter_services():
    """Everything else on the server: services, signals, the pipeline, models, commands."""
    others = {*iter_request_modules(), *iter_jobs_and_tools()}
    yield from (path for path in _server_modules() if path not in others)


def iter_production_modules():
    yield from (GRAPHQL_DIR.parent).rglob("*.py")
    yield from _server_modules()


def _server_modules():
    root = GRAPHQL_DIR.parents[1] / "opencontractserver"
    for path in root.rglob("*.py"):
        parts = path.relative_to(root).parts
        if not {"tests", "migrations"}.intersection(parts) and not path.stem.startswith(
            "test"
        ):
            yield path


def iter_request_modules():
    """Where a request names a row by its id: GraphQL, sockets, MCP and REST views."""
    yield from iter_graphql_modules()
    root = GRAPHQL_DIR.parents[1]
    yield from (root / "config/websocket").rglob("*.py")
    for path in _server_modules():
        parts = path.relative_to(root / "opencontractserver").parts
        if "services" in parts:
            continue
        if parts[0] == "mcp" or path.stem.endswith("views") or "views" in parts:
            yield path


# Who made a row. Messages, revisions and reports call that person their author.
_AUTHORS: frozenset[str] = frozenset({"creator", "creator_id", "author", "author_id"})
# A parameter with one of these names says who a function acts for.
_ACTORS: frozenset[str] = TOOL_ACTOR_IDENTITY_PARAMS | {
    "acting_user",
    "actor",
    "author",
    "creator",
    "requesting_user",
    "user",
    "user_obj",
}
_REQUESTERS: frozenset[str] = _ACTORS | {"info", "request"}
_IDS: frozenset[str] = frozenset({"pk", "id"})


def inline_authorization(source: str):
    """Find direct permission APIs, grant tables, and comparisons with the creator.

    Inspect references, including callbacks supplied to sync_to_async. Creator
    presence checks and data filters are not necessarily authorization.
    """
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [alias.name for alias in node.names]
            if isinstance(node, ast.ImportFrom) and node.module:
                names.append(node.module)
        elif isinstance(node, ast.Attribute):
            names = [node.attr]
        elif isinstance(node, ast.Name):
            names = [node.id]
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
        ):
            names = []
            if len(node.args) > 1 and isinstance(node.args[1], ast.Constant):
                name = node.args[1].value
                if name in FORBIDDEN_NAMES:
                    yield node.lineno, name
        else:
            continue
        for name in names:
            if (
                name in FORBIDDEN_NAMES
                or name.split(".")[0] in OBJECT_PERMISSION_LIBRARIES
                or name.endswith(("UserObjectPermission", "GroupObjectPermission"))
            ):
                yield node.lineno, name

    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            sides = [node.left, *node.comparators]
            authors = [side for side in sides if _is_the_author(side)]
            # Compare a requester with the creator, not two records' lineage.
            if authors and any(
                (_name(value) or getattr(value, "value", None)) in _REQUESTERS
                for side in sides
                if side not in authors
                for value in ast.walk(side)
            ):
                yield node.lineno, "creator comparison"


def superuser_checks(source: str):
    """Yield the lines that read ``is_superuser``, on a user or in a query."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute):
            names = [node.attr]
        elif isinstance(node, ast.Call):
            names = [(keyword.arg or "").split("__")[-1] for keyword in node.keywords]
            if _called(node) == "getattr":
                names += [str(getattr(value, "value", "")) for value in node.args[1:2]]
        else:
            continue
        if "is_superuser" in names:
            yield node.lineno


def _is_the_author(value: ast.AST) -> bool:
    """``row.creator``, ``row.creator_id`` or ``row.creator.id``."""
    if isinstance(value, ast.Attribute) and value.attr in _IDS:
        value = value.value
    return isinstance(value, ast.Attribute) and value.attr in _AUTHORS


# ---------------------------------------------------------------------------
# Lookups by id
# ---------------------------------------------------------------------------
#
# A caller names a row by its id or slug. Fetching that row by ``creator=user``
# skips grants and, worse, ethical walls. Fetching it by its name alone leaves the
# check to whoever edits the function next.

_MANAGERS: frozenset[str] = frozenset(
    {"objects", "all_objects", "_base_manager", "_default_manager"}
)
_FETCHES: frozenset[str] = frozenset({"get", "aget", "first", "afirst"})
_SHORTCUTS: frozenset[str] = frozenset(
    {"get_object_or_404", "aget_object_or_404", "get_list_or_404", "aget_list_or_404"}
)
_BULK: frozenset[str] = frozenset({"in_bulk", "ain_bulk"})
_COLLECTIONS: frozenset[str] = frozenset({"list", "set", "tuple", "sorted", "dict"})
# A vote belongs to whoever cast it, and nobody else ever acts on it. A temporary
# file belongs to the task that was queued for it. Accounts have rules of their own
# (``users/services``).
_EXEMPT_MODELS: frozenset[str] = frozenset(
    {
        "ConversationVote",
        "CorpusVote",
        "MessageVote",
        "TemporaryFileHandle",
        "User",
        "user_model",
        "vote_model",
    }
)


class _DirectCalls(ast.NodeTransformer):
    """``sync_to_async(f)(x)`` becomes ``f(x)``."""

    def visit_Call(self, node: ast.Call) -> ast.AST:
        self.generic_visit(node)
        wrapper = node.func
        if (
            isinstance(wrapper, ast.Call)
            and wrapper.args
            and (_called(wrapper) or "").endswith("sync_to_async")
        ):
            node.func = wrapper.args[0]
        return node


def _manager_chain(node: ast.expr) -> tuple[str | None, list[ast.Call]]:
    """The model a query starts from and the calls made on it, last call first."""
    calls = []
    while True:
        if isinstance(node, ast.Call):
            calls.append(node)
            node = node.func
        elif isinstance(node, ast.Attribute):
            if node.attr in _MANAGERS:
                return _name(node.value), calls
            node = node.value
        else:
            return None, calls


def _name(node: ast.AST) -> str | None:
    """``b`` for both ``b`` and ``a.b``."""
    return getattr(node, "attr", getattr(node, "id", None))


def _called(call: ast.Call) -> str | None:
    """``get`` for ``Model.objects.get()`` and for a plain ``get()``."""
    return _name(call.func)


def _in_hand(value: ast.AST) -> bool:
    """Whether these ids come from rows, and not from whoever calls the function."""
    if isinstance(value, ast.Attribute):
        return value.attr == "pk"  # Only a row has one.
    if isinstance(value, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
        return isinstance(value.elt, ast.Attribute)
    if isinstance(value, ast.Call):
        if _called(value) in _COLLECTIONS and value.args:
            return _in_hand(value.args[0])
        return _called(value) in {"values", "values_list"}
    return False


def _names_rows(keyword: ast.keyword) -> bool:
    """Whether a lookup such as ``pk=``, ``id__in=`` or ``owner__slug=`` names rows."""
    path = (keyword.arg or "").split("__")
    if path[-1] in {"in", "exact", "iexact"}:
        path.pop()
    named = path[-1:] == ["slug"] or (len(path) == 1 and path[0] in _IDS)
    return named and not _in_hand(keyword.value)


def _asks_for_the_author(call: ast.Call) -> bool:
    """``creator=user``, ``extract__creator_id=pk``, or the same inside a ``Q``."""
    conditions = [
        inner
        for argument in call.args
        for inner in ast.walk(argument)
        if isinstance(inner, ast.Call) and _called(inner) == "Q"
    ]
    for keyword in [word for item in (call, *conditions) for word in item.keywords]:
        path = (keyword.arg or "").split("__")
        while path and path[-1] in {*_IDS, "exact"}:
            path.pop()
        if (path and path[-1] in _AUTHORS) and not isinstance(
            keyword.value, ast.Constant
        ):
            return True
    return False


def _functions(tree: ast.Module) -> dict[ast.AST, ast.AST]:
    """The function or method each node is in. An inner function counts as its outer."""
    owners: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):  # Outer functions come first.
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for inner in ast.walk(node):
                owners.setdefault(inner, node)
    return owners


def _acting_for_a_user(tree: ast.AST) -> set[ast.AST]:
    """The nodes inside functions that are told whom they act for."""
    return {
        inner
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and _ACTORS.intersection(
            arg.arg
            for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
        )
        for inner in ast.walk(node)
    }


def lookups_without_policy(source: str, *, for_a_user: bool = False):
    """Yield ``(lineno, function, what)`` for rows found by creator, id or slug alone.

    ``owned_rows`` serves what stays with the author, ``BaseService.get_or_none``
    the rest. A query that filters on anything else, a policy ``Q`` included, is
    left to review. So is ``pk=row.pk``, which reads or locks a row in hand again,
    and a query that is handed to a function, which may be the one that narrows it.

    ``for_a_user`` skips ids in functions that take no user. Tasks and tools hand ids
    to each other as well, and nobody has to be asked about those.
    """
    tree = _DirectCalls().visit(ast.parse(source))
    functions = _functions(tree)
    told = _acting_for_a_user(tree) if for_a_user else set(ast.walk(tree))
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    continued = {
        call.func.value for call in calls if isinstance(call.func, ast.Attribute)
    }
    handed_over = {
        argument
        for call in calls
        if _called(call) not in _COLLECTIONS
        for argument in (*call.args, *(keyword.value for keyword in call.keywords))
    }
    for node in calls:
        shortcut = _called(node) in _SHORTCUTS and bool(node.args)
        if shortcut:
            rows = node.args[0]
            model, chain = _manager_chain(rows)
            # A model, not a variable that holds a queryset.
            name = _name(rows)
            if not chain and name and name[0].isupper():
                model = name
        elif isinstance(node.func, ast.Attribute):
            model, chain = _manager_chain(node)
        else:
            continue
        if model is None or model in _EXEMPT_MODELS:
            continue
        function = getattr(functions.get(node), "name", "the module")
        narrowing = [
            call for call in chain if _called(call) in {"get", "aget", "filter"}
        ]
        if (shortcut or node in narrowing) and _asks_for_the_author(node):
            yield node.lineno, function, f"{model} by creator"
            continue
        if node not in told:
            continue
        keywords = [keyword for call in narrowing for keyword in call.keywords]
        complete = not any(call.args for call in narrowing)
        if shortcut:
            keywords += node.keywords
            complete = complete and len(node.args) == 1
        last = node not in continued and node not in handed_over
        fetched = shortcut or _called(node) in _FETCHES or last
        if _called(node) in _BULK and node.args and not _in_hand(node.args[0]):
            named = complete and not keywords
        else:
            named = complete and bool(keywords) and all(map(_names_rows, keywords))
        if fetched and named:
            by = "slug" if "slug" in "".join(k.arg or "" for k in keywords) else "id"
            yield node.lineno, function, f"{model} by {by}"


# ---------------------------------------------------------------------------
# Lookups that the audit trail does not see
# ---------------------------------------------------------------------------
#
# ``BaseService.get_or_none``, ``is_readable`` and ``find`` tell the audit trail what
# somebody asked for and cannot read. The same lookup written out does not.

_READABLE_ROWS: frozenset[str] = frozenset(
    {
        "filter_visible",
        "filter_visible_qs",
        "get_corpus_documents",
        "get_corpus_documents_visible_to_user",
        "rows_by_own_rights",
        "visible_to_user",
    }
)
_SINGLE: frozenset[str] = _FETCHES | {"exists", "aexists"}


def unseen_lookups(source: str):
    """Yield ``(lineno, function)`` where one row is picked by ID or slug from those that
    a person can read."""
    tree = ast.parse(source)
    functions = _functions(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or _called(node) not in _SINGLE:
            continue
        chain: list[ast.Call] = []
        inner: ast.expr = node
        while isinstance(inner, (ast.Call, ast.Attribute)):
            if isinstance(inner, ast.Call):
                chain.append(inner)
                inner = inner.func
            else:
                inner = inner.value
        if _READABLE_ROWS.intersection(map(_called, chain)) and any(
            keyword.arg in {*_IDS, "slug"}
            for call in chain
            for keyword in call.keywords
        ):
            yield node.lineno, getattr(functions.get(node), "name", "the module")


# Asking any of these is deciding about access, whichever service it is asked of.
_DECISIONS: frozenset[str] = frozenset(
    {
        "allowed",
        "by_own_rights",
        "checked",
        "corpus_to_run_in",
        "creation_parents",
        "filter_retrievable",
        "filter_visible",
        "filter_visible_qs",
        "find",
        "for_upload",
        "get_all_or_none",
        "get_by_address",
        "get_for_user",
        "get_message_for_edit",
        "get_or_none",
        "has_own_rights",
        "has_perm",
        "has_perms",
        "is_checked",
        "is_locked_by_other",
        "is_readable",
        "is_staff",
        "is_superuser",
        "not_found",
        "one_of",
        "opened",
        "own_row",
        "owned_rows",
        "owns",
        "place_for",
        "published",
        "refused",
        "require_all_deletable",
        "require_deletable",
        "require_permission",
        "retrieval_documents",
        "rights",
        "rights_by_name",
        "schema_for",
        "shared_beyond",
        "shared_with",
        "still_allowed",
        "unwalled",
        "user_can",
        "user_has",
        "user_has_permission",
        "valid_endpoints",
        "visible_to_user",
        "went_without",
    }
)
# So is asking a rule of a service, which is called something like these, or looking up
# what one of its methods is to change.
_A_RULE = re.compile(
    r"^(editable|readable|runnable|startable|administers)(_|$)|(^|_)(can|may|check)(_|$)"
    r"|^require_|^get_\w+_by_\w+$|(able|_error|_to_change)$"
)
_PACKAGE = "opencontractserver.shared.services.authorization"


def access_decisions(source: str):
    """Yield ``(lineno, function, what)`` where code asks about access by itself, and not a
    service that carries something out.

    That is every use of the authorization package, of the questions that each service
    inherits from ``BaseService``, of the rules that a service has besides, and of the flags
    of an account. It counts also if the function is only named, and called elsewhere.
    """
    tree = ast.parse(source)
    functions = _functions(tree)
    asked: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            asked |= {
                alias.asname or alias.name.partition(".")[0]
                for alias in node.names
                if alias.name.startswith(_PACKAGE)
            }
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            asked |= {
                alias.asname or alias.name
                for alias in node.names
                if f"{module}.{alias.name}".startswith(_PACKAGE)
                or (module.startswith("opencontractserver") and _decides(alias.name))
            }
    for node in ast.walk(tree):
        where = getattr(functions.get(node), "name", "the module")
        if isinstance(node, ast.Name) and node.id in asked:
            yield node.lineno, where, node.id
        elif isinstance(node, ast.Attribute) and (
            _decides(node.attr) or node.attr == _PACKAGE.rpartition(".")[2]
        ):
            yield node.lineno, where, node.attr


def _decides(name: str) -> bool:
    return name in _DECISIONS | _rules() or _A_RULE.search(name) is not None


@lru_cache(maxsize=None)
def _rules() -> frozenset[str]:
    """The public methods in the modules that hold the rules of an app."""
    root = GRAPHQL_DIR.parents[1] / "opencontractserver"
    return frozenset(
        method.name
        for pattern in ("*_rules.py", "import_destinations.py")
        for path in root.glob(f"*/services/{pattern}")
        for each in ast.parse(path.read_text(encoding="utf-8")).body
        if isinstance(each, ast.ClassDef)
        for method in each.body
        if isinstance(method, ast.FunctionDef) and not method.name.startswith("_")
    )


def _imports_from(tree: ast.Module, package: str) -> Iterator[tuple[str, str]]:
    """``(full name, local name)`` for each ``from … import …`` of a module in ``package``."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            above = package.split(".")[: len(package.split(".")) + 1 - node.level]
            start = ".".join(above) if node.level else ""
            origin = ".".join(filter(None, (start, node.module)))
            for alias in node.names:
                yield f"{origin}.{alias.name}", alias.asname or alias.name


def authorization_imports(source: str, package: str = "") -> dict[str, str]:
    """What a module in ``package`` has from the authorization package, by its name there.
    Others can import it from that module as well."""
    return {
        local: name
        for name, local in _imports_from(ast.parse(source), package)
        if name.startswith(f"{_PACKAGE}.")
    }


def authorization_names(
    source: str,
    modules: Collection[str],
    package: str = "",
    passed_on: Mapping[str, str] = MappingProxyType({}),
) -> Iterator[str]:
    """What ``source`` uses of the authorization package, as ``module.name``.

    ``modules`` are the modules of the package. Its own functions are in ``__init__``. A
    module that is imported and never used is there by itself. ``package`` is the one that
    ``source`` is in, for relative imports. ``passed_on`` has the full names under which
    other modules offer something of the package, and what it is.
    """
    tree = ast.parse(source)
    # Local names of the package, of its modules and of the packages that it is in.
    # Two functions may import different things under one name.
    leads: dict[str, set[str]] = defaultdict(set)
    loaded = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                loaded.add(alias.name)
                top = alias.name.partition(".")[0]
                if alias.asname or top == _PACKAGE.partition(".")[0]:
                    leads[alias.asname or top].add(alias.name if alias.asname else top)
    for name, local in _imports_from(tree, package):
        name = passed_on.get(name, name)
        inside = name.removeprefix(f"{_PACKAGE}.")
        if inside != name and inside not in modules:
            yield inside if "." in inside else f"__init__.{inside}"
        else:
            leads[local].add(name)
            loaded.add(name)
    used: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            local, _, rest = ast.unparse(node.value).partition(".")
            for lead in leads.get(local, ()):
                path = ".".join(filter(None, (lead, rest, node.attr)))
                if not path.startswith(f"{_PACKAGE}.") and path not in passed_on:
                    continue
                used |= {path.rpartition(".")[0], _PACKAGE}
                inside = passed_on.get(path, path).removeprefix(f"{_PACKAGE}.")
                if inside.count(".") == 1:
                    yield inside
                elif "." not in inside and inside not in modules:
                    yield f"__init__.{inside}"
    for name in loaded - used:
        if name.startswith(_PACKAGE):
            yield name.rpartition(".")[2]


_NOT_FOUND: frozenset[str] = frozenset({"not_found", "note_not_found"})


def one_sided_lookups(source: str):
    """Yield ``(lineno, function)`` where the audit trail gets what somebody did not find,
    and never what they did (``opened``)."""
    tree = ast.parse(source)
    functions = _functions(tree)
    missed: dict[ast.AST | None, int] = {}
    opened: set[ast.AST | None] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        # ``(opened if row else not_found)(…)`` calls either.
        func = node.func
        either = [func.body, func.orelse] if isinstance(func, ast.IfExp) else [func]
        names = {_name(each) for each in either}
        if "opened" in names:
            opened.add(functions.get(node))
        elif _NOT_FOUND & names:
            missed.setdefault(functions.get(node), node.lineno)
    for function, line in missed.items():
        if function not in opened:
            yield line, getattr(function, "name", "the module")


# ---------------------------------------------------------------------------
# Retrieval scope
# ---------------------------------------------------------------------------
#
# A vector store ranks rows. It does not decide who may see them: that is
# ``BaseService.filter_retrievable`` (rule in
# ``shared/services/authorization/retrieval.py``) for document content and
# ``BaseService.filter_visible`` (rule in ``authorization/discussions.py``) for
# conversations and messages. The store package once held four hand-written
# copies of the first rule and a narrower copy of the second.

VECTOR_STORE_DIR: Path = (
    GRAPHQL_DIR.parents[1] / "opencontractserver/llms/vector_stores"
)

# Reaching one of these through its manager skips the scope entirely.
SCOPED_MODELS: frozenset[str] = frozenset(
    {
        "Annotation",
        "Relationship",
        "Document",
        "Corpus",
        "Note",
        "Conversation",
        "ChatMessage",
    }
)
# Filtering on one of these is a decision about ownership or publication.
ACCESS_FIELDS: frozenset[str] = frozenset({"is_public", "creator", "creator_id"})


def inline_retrieval_rules(source: str):
    """Yield ``(lineno, what)`` for each permission decision made in a store."""
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Attribute)
            and node.attr == "objects"
            and isinstance(node.value, ast.Name)
            and node.value.id in SCOPED_MODELS
        ):
            yield node.lineno, f"{node.value.id}.objects"
        elif isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg in ACCESS_FIELDS:
                    yield node.lineno, f"{keyword.arg}="

"""Each question about access has one name.

Inside the package the docstring of ``authorization/__init__.py`` has them, and for everybody
else the table in the guide.
"""

import ast
import re
from importlib import import_module

from opencontractserver.shared.architecture_audit import (
    GRAPHQL_DIR,
    iter_production_modules,
)
from opencontractserver.shared.services import BaseService, authorization
from opencontractserver.shared.services.authorization.explain import load_service_rules

ROOT = GRAPHQL_DIR.parents[1]
PACKAGE = ROOT / "opencontractserver/shared/services/authorization"
GUIDE = ROOT / "docs/permissioning/consolidated_permissioning_guide.md"
PATTERNS = ROOT / "docs/architecture/query_permission_patterns.md"
# In ``shared/``: what other services and the generic mutations use.
OF_NO_APP = {"BaseService", "RecordService", "TreeTraversalService"}

# The modules about any model. The functions of the others are about something, and called
# after it: ``can_edit_message``.
GENERAL = ("__init__", "lookups", "policies", "roles", "standard")

# What else these have. None of it says what somebody may do with a row.
OTHERS = {
    "finds a row, or nothing": {
        "find",
        "lookup",
        "lookup_all",
        "one_of",
        "is_readable",
    },
    "leaves a record": {"codename", "not_found", "opened", "refused", "went_without"},
    "loads what a check looks up": {"load_for_checks"},
    "is a part of ``by_own_rights`` or ``has_own_rights``": {
        "get_users_permissions_for_obj",
        "grant_ids",
        "granted_to_groups",
        "is_shown_by_public_corpus",
        "shown_by_public_corpus",
        "shown_label_sets",
    },
    "is ``by_own_rights``, for the pipeline, which walls do not stop": {
        "readable_but_for_walls",
    },
    "says who somebody is, or who reads something": {
        "is_authority_admin",
        "is_creator",
        "readers_among",
        "shared_beyond",
        "shared_with",
    },
    "is what the API calls some rights": {"rights_by_name"},
    "is about a lock": {"is_locked_by_other"},
    "describes the policies": {
        "policy_for",
        "published",
        "takes_grants",
        "parents_of",
    },
}


def functions(module):
    tree = ast.parse((PACKAGE / f"{module}.py").read_text(encoding="utf-8"))
    return {
        node.name: node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and not node.name.startswith("_")
    }


def aliases(module, names):
    """``other = can``: a second name for one of ``names``."""
    tree = ast.parse((PACKAGE / f"{module}.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Name):
            if node.value.id in names:
                yield from (
                    each.id for each in node.targets if isinstance(each, ast.Name)
                )


def in_the_docstring():
    questions = (authorization.__doc__ or "").partition("\n* ")[2].partition("\n\n")[0]
    return set(re.findall(r"``(\w+)``", questions)) | {"may"}


def test_each_question_has_one_name():
    """Use one of these. A new one goes into the docstring, with the question it answers."""
    named = in_the_docstring()
    found = {name for module in GENERAL for name in functions(module)}
    others = set().union(*OTHERS.values())
    assert not (new := found - named - others), f"Not in the docstring: {sorted(new)}"
    assert not (gone := (others | named) - found), f"No such function: {sorted(gone)}"
    assert not (both := others & named), f"In the docstring as well: {sorted(both)}"


def only_passes_on(function, names):
    """Whether it returns what one of ``names`` says about its own person and row."""
    body = [each for each in function.body if not isinstance(each, ast.Expr)]
    if len(body) != 1 or not isinstance(body[0], ast.Return):
        return False
    call = body[0].value
    if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name):
        return False
    own = {each.arg for each in (*function.args.args, *function.args.kwonlyargs)}
    about = [each.id for each in call.args[:2] if isinstance(each, ast.Name)]
    return call.func.id in names and len(about) == 2 and set(about) <= own


def test_nothing_is_a_second_name():
    """``may(user, corpus, P.UPDATE)`` says it. A function that only says the same would
    have to be looked up."""
    one_row = {"can", "has_own_rights", "may", "owns"}
    hits = []
    for path in sorted(PACKAGE.glob("*.py")):
        module = path.stem
        hits += [f"{module}.{name}" for name in aliases(module, one_row)]
        hits += [
            f"{module}.{name}"
            for name, function in functions(module).items()
            if only_passes_on(function, one_row)
        ]
    assert not hits, f"Call what these call: {hits}"


# What ``corpuses.py`` has besides the five questions about the documents of a corpus: conditions
# of a query.
ABOUT_SOMETHING_ELSE = {"on_one_of", "shown_in", "without_deleted_documents"}


def test_documents_in_a_corpus_are_five_questions():
    """A parameter of one of these says more: all corpuses, the past, or some rows."""
    five = {"active_paths", "covered_paths", "readable_paths"}
    five |= {"covered_documents", "documents_in_corpus"}
    assert functions("corpuses").keys() == five | ABOUT_SOMETHING_ELSE
    elsewhere = {
        f"{path.stem}.{name}"
        for path in PACKAGE.glob("*.py")
        for name, function in functions(path.stem).items()
        if {"corpus_id", "corpus_pk"}
        & {each.arg for each in (*function.args.args, *function.args.kwonlyargs)}
        and re.search(r"paths|documents", name)
        and path.stem != "corpuses"
    }
    # Where somebody may annotate, and where a search looks.
    assert elsewhere == {"annotations.creation_paths", "retrieval.source_documents"}


def test_the_guide_says_which_function_to_call():
    """Every question that ``BaseService`` answers, and the methods of services named there."""
    text = GUIDE.read_text(encoding="utf-8")
    section = text.partition("## Which function do I call?")[2].partition("\n## ")[0]
    named = set(re.findall(r"`(\w+)[`(]", section))
    questions = {name for name in vars(BaseService) if not name.startswith("_")}
    missing = questions - named - {"clamp_pagination", "log_action"}
    assert not missing, f"Say in {GUIDE.name} what these are for: {sorted(missing)}"

    load_service_rules()
    services = {each.__name__: each for each in _subclasses(BaseService)}
    methods = re.findall(r"`(\w+Service)\.(\w+)", section)
    assert len(methods) > 10
    gone = [
        f"{service}.{method}"
        for service, method in methods
        if not hasattr(services.get(service), method)
    ]
    assert not gone, f"No such method: {gone}"


def test_the_catalogue_has_every_service():
    """And nothing that is gone. ``…Rules`` are part of the service that inherits them."""
    services = {
        name: getattr(import_module(".".join(module.parts)), name)
        for path in iter_production_modules()
        for name in re.findall(
            r"^class (\w+Service)\b", path.read_text(encoding="utf-8"), re.M
        )
        if (module := path.relative_to(ROOT).with_suffix(""))
    }
    rows = re.findall(
        r"^\| `\w+` \| (.*?) \| (.*) \|$", PATTERNS.read_text(encoding="utf-8"), re.M
    )
    listed = {
        name for named, _ in rows for name in re.findall(r"`(\w+Service)`", named)
    }
    unlisted = services.keys() - listed - OF_NO_APP
    assert not unlisted, f"Add to {PATTERNS.name}: {sorted(unlisted)}"
    assert not listed - services.keys(), sorted(listed - services.keys())
    gone = [
        f"{named}: {method}"
        for named, methods in rows
        for method in re.findall(r"`(\w+)`", methods)
        if not any(
            hasattr(services.get(name), method)
            for name in re.findall(r"`(\w+Service)`", named)
        )
    ]
    assert not gone, f"No such method: {gone}"


def _subclasses(kind):
    for each in kind.__subclasses__():
        yield each
        yield from _subclasses(each)

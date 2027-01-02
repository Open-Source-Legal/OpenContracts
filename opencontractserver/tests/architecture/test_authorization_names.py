"""Each question about access has one name, and the docs have a table of them."""

import ast
import re

from opencontractserver.shared.architecture_audit import GRAPHQL_DIR

ROOT = GRAPHQL_DIR.parents[1]
PACKAGE = ROOT / "opencontractserver/shared/services/authorization"
DOCS = ROOT / "docs/architecture/query_permission_patterns.md"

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
    "compares two accounts": {"may_do_more"},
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


def in_the_table():
    section = DOCS.read_text(encoding="utf-8").partition(
        "### Names inside the authorization package"
    )[2]
    rows = [line for line in section.partition("\n## ")[0].splitlines() if "|" in line]
    return {name for row in rows for name in re.findall(r"`(\w+)`", row)} | {"may"}


def test_each_question_has_one_name():
    """Use one of these. A new one goes into the table, with the question it answers."""
    named = in_the_table()
    found = {name for module in GENERAL for name in functions(module)}
    others = set().union(*OTHERS.values())
    assert not (new := found - named - others), f"Not in {DOCS.name}: {sorted(new)}"
    assert not (gone := (others | named) - found), f"No such function: {sorted(gone)}"
    assert not (both := others & named), f"In the table as well: {sorted(both)}"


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


# What ``corpuses.py`` has besides the five questions about the documents of a corpus.
ABOUT_SOMETHING_ELSE = {
    # Conditions of a query.
    "on_one_of",
    "shown_in",
    "without_deleted_documents",
    # One document, and publishing.
    "can_open",
    "can_replace_document",
    "check_publication",
    "document_record_error",
    "version_tree_owner_id",
    # Folders, the shared memory, moderators.
    "can_access_folder",
    "folder_paths",
    "folder_paths_in",
    "folder_that_has_to_stay",
    "folders_in",
    "can_change_memory",
    "can_read_memory",
    "can_view_moderators",
}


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

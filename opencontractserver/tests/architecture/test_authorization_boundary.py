"""There is one way in to the rules about access.

A question about any kind of row goes to ``BaseService``, and one about a certain kind to
the service of its app. They ask the package ``shared/services/authorization``. What others
may import from there is listed here.
"""

from pathlib import Path

import pytest

from opencontractserver.shared.architecture_audit import (
    GRAPHQL_DIR,
    authorization_imports,
    authorization_names,
    iter_production_modules,
)

ROOT = GRAPHQL_DIR.parents[1]
PACKAGE = ROOT / "opencontractserver/shared/services/authorization"
SERVICES = "opencontractserver.shared.services"
MOST_NAMES = 40

# What the package stands behind: ``BaseService``, ``visible_to_user`` and ``user_can``, the
# audit trail, and the storing of grants.
DOORS = {
    "opencontractserver/shared/Managers.py",
    "opencontractserver/shared/QuerySets.py",
    "opencontractserver/shared/refusals.py",
    "opencontractserver/shared/services/base.py",
    "opencontractserver/shared/user_can_mixin.py",
    "opencontractserver/users/models.py",
    "opencontractserver/utils/permissioning.py",
}

OPEN = {
    "roles.site_admin",
    "roles.is_creator",
    "roles.is_authority_admin",
    # Ethical walls.
    "ethical_walls.walled",
    "ethical_walls.walled_rows",
    "ethical_walls.fence",
    "ethical_walls.scope_fence",
    "ethical_walls.walls_for",
    "standard.readable_but_for_walls",
    "wall_cover.copy_walls",
    "wall_cover.hand_down",
    "wall_cover.register_cascades",
    # The documents of a corpus.
    "corpuses.active_paths",
    "corpuses.covered_paths",
    "corpuses.readable_paths",
    "corpuses.covered_documents",
    "corpuses.documents_in_corpus",
    # Annotations, and what somebody may do where they are.
    "annotations.corpus_rows",
    "annotations.document_rows",
    "annotations.rows_in_corpus",
    "annotations.creation_paths",
    "annotations.attached_count",
    "annotation_rights.parent_rights",
    "annotation_rights.view_rights",
    "parents.row_by_id",
    # Conversations.
    "discussions.readers",
    "discussions.walled_off",
    "discussions.lost_threads",
    "discussions.open_to_every_reader",
    # Results, and what refers to something.
    "sources.unwalled_cells",
    "links.citations_by_source",
    "links.citations_of_hidden_targets",
    # Deleting takes something of others along.
    "deletion.column_reaches_beyond",
    "labels.label_reaches_beyond",
    # People and agents.
    "discovery.profiles",
    "discovery.sources_out_of_reach",
    "corpus_actions.RunScope",
    # Explaining.
    "explain.explain_access",
    "other_rules.also_decides",
}


def _imported() -> dict[str, set[str]]:
    """Each name, and the modules outside the package that use it."""
    modules = {path.stem for path in PACKAGE.glob("*.py")}
    outside = [
        path for path in iter_production_modules() if PACKAGE not in path.parents
    ]
    sources = {
        path.relative_to(ROOT): path.read_text(encoding="utf-8") for path in outside
    }
    passed_on = {
        f"{'.'.join(path.with_suffix('').parts).removesuffix('.__init__')}.{local}": name
        for path, source in sources.items()
        for local, name in authorization_imports(
            source, ".".join(path.parent.parts)
        ).items()
    }
    assert f"{SERVICES}.base.may" in passed_on
    found: dict[str, set[str]] = {}
    for path, source in sources.items():
        if path.as_posix() not in DOORS:
            package = ".".join(path.parent.parts)
            for name in authorization_names(source, modules, package, passed_on):
                found.setdefault(name, set()).add(path.as_posix())
    return found


def test_few_names_are_imported_from_outside():
    found = _imported()
    new = {name: sorted(found[name]) for name in found.keys() - OPEN}
    assert not new, (
        "Ask BaseService, or the service of the app. If there is no other way, add the "
        f"name here: {new}"
    )
    gone = OPEN - found.keys()
    assert not gone, f"Nobody imports these any more. Take them out: {sorted(gone)}"
    assert len(OPEN) <= MOST_NAMES


def test_the_doors_are_there():
    assert not [door for door in DOORS if not Path(ROOT / door).is_file()]


@pytest.mark.parametrize(
    "source, expected",
    [
        ("from {p} import refused", {"__init__.refused"}),
        ("from {p}.roles import owns as mine", {"roles.owns"}),
        ("from {p} import corpuses as c\nc.can_open(u, d)", {"corpuses.can_open"}),
        ("from {p} import corpuses as c\nrun(c.can_open)", {"corpuses.can_open"}),
        ("import {p}.roles as r\nr.owns(u, d)", {"roles.owns"}),
        ("import {p}.roles\n{p}.roles.owns(u, d)", {"roles.owns"}),
        ("from {s} import authorization as a\na.may(u, d)", {"__init__.may"}),
        ("from {s} import authorization\nauthorization.roles.owns()", {"roles.owns"}),
        ("from {p} import corpuses", {"corpuses"}),
        ("import {p}.roles", {"roles"}),
        (
            "def f():\n    from {p} import corpuses\n    corpuses.can_open(u, d)\n"
            "def g():\n    from opencontractserver import corpuses",
            {"corpuses.can_open"},
        ),
        ("import {p}.roles\nregister({p}.roles)", {"roles"}),
        ("def f():\n    from {p}.roles import owns", {"roles.owns"}),
        ("from .authorization.roles import owns", {"roles.owns"}),
        ("from .authorization import refused", {"__init__.refused"}),
        ("from ..services.authorization import roles\nroles.owns()", {"roles.owns"}),
        ("from . import authorization as a\na.roles.owns(u, d)", {"roles.owns"}),
        ("import {s} as s\ns.authorization.roles.owns(u, d)", {"roles.owns"}),
        (
            "from opencontractserver.shared import services\n"
            "services.authorization.may(u, d)",
            {"__init__.may"},
        ),
        # Something that ``base.py`` has from there.
        ("from {s}.base import BaseService, may", {"__init__.may"}),
        ("from .base import owns as mine", {"roles.owns"}),
        ("from {s} import base\nbase.owns(u, d)", {"roles.owns"}),
        ("from {s} import BaseService", set()),
        ("from .base import BaseService\nBaseService.owns(u, d)", set()),
    ],
)
def test_it_sees_each_way_to_import(source, expected):
    base = "from .authorization import may\nfrom {p}.roles import owns"
    package = f"{SERVICES}.authorization"
    passed_on = {
        f"{SERVICES}.base.{local}": name
        for local, name in authorization_imports(
            base.format(p=package), SERVICES
        ).items()
    }
    names = authorization_names(
        source.format(p=package, s=SERVICES),
        {"corpuses", "roles"},
        SERVICES,
        passed_on,
    )
    assert set(names) == expected

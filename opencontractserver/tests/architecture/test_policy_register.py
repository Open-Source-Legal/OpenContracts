"""Every model says who decides about it: a policy, or the register of the others."""

import re
from pathlib import Path

import pytest
from django.apps import apps

import opencontractserver
from opencontractserver.shared.services.authorization.policies import (
    DECIDED_ELSEWHERE,
    POLICIES,
    policy_for,
)
from opencontractserver.shared.services.authorization.rules import Rule

ROOT = Path(opencontractserver.__file__).parent


def _own_models():
    """Our models. The tables of grants (``shared.permissions``) belong to their model."""
    for config in apps.get_app_configs():
        if not config.name.startswith("opencontractserver."):
            continue
        for model in config.get_models():
            label = model._meta.label_lower
            if not re.search(r"(user|group)objectpermission$", label):
                yield model


def test_every_model_is_in_one_of_the_two_lists():
    ours = {model._meta.label_lower for model in _own_models()}
    both = POLICIES.keys() & DECIDED_ELSEWHERE.keys()
    assert not both, f"In both lists: {sorted(both)}"
    unknown = ours - POLICIES.keys() - DECIDED_ELSEWHERE.keys()
    assert not unknown, (
        "Give these a rule in POLICIES, or say in DECIDED_ELSEWHERE who decides: "
        f"{sorted(unknown)}"
    )
    gone = DECIDED_ELSEWHERE.keys() - ours
    assert not gone, f"No such model: {sorted(gone)}"


def test_the_places_named_in_the_register_exist():
    for label, where in DECIDED_ELSEWHERE.items():
        for path in re.findall(r"[\w/]+/[\w/.]+", where):
            assert (ROOT / path.rstrip(".")).exists(), f"{label}: {path}"


def _kinds_of_rule(kind=Rule):
    for each in kind.__subclasses__():
        yield each
        yield from _kinds_of_rule(each)


def test_who_changes_a_row_is_said_once():
    """One ``Rule`` is both the check and the query. Every part of it has both, next to
    each other. ``tests/permissioning/test_rights_of_lists.py`` compares them for each model.
    """
    for label, policy in POLICIES.items():
        assert isinstance(policy.change, Rule), label
    for kind in _kinds_of_rule():
        both = {"where", "allows"}
        own = both & vars(kind).keys()
        assert own in (set(), both), f"{kind.__qualname__} has only {own}"


def test_a_model_decided_elsewhere_refuses_and_says_where():
    label = "users.automationcredential"
    with pytest.raises(TypeError, match="services/automation_credentials.py"):
        policy_for(apps.get_model(label))

"""Every model says who decides about it: a policy, or the register of the others."""

import re
from pathlib import Path

import pytest
from django.apps import apps

import opencontractserver
from opencontractserver.shared.services.authorization.policies import (
    DECIDED_ELSEWHERE,
    POLICIES,
    Policy,
    policy_for,
)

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


def test_who_changes_a_row_is_a_check_and_a_query():
    """``can`` asks the first, ``allowed`` the second. They are compared for each model in
    ``tests/permissioning/test_rights_of_lists.py``."""
    defaults = Policy._field_defaults
    for label, policy in POLICIES.items():
        has_check = policy.change is not defaults["change"]
        has_query = policy.changeable is not defaults["changeable"]
        assert has_check == has_query, label


def test_a_model_decided_elsewhere_refuses_and_says_where():
    label = "users.automationcredential"
    with pytest.raises(TypeError, match="services/automation_credentials.py"):
        policy_for(apps.get_model(label))

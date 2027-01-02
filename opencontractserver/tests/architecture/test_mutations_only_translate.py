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
from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization.explain import load_service_rules
from opencontractserver.shared.services.authorization.other_rules import SERVICE_RULES
from opencontractserver.tests.architecture.listed import assert_only

# ``serializers.py`` checks what the mutations write, and ``core/mutations.py`` runs some.
_BESIDES = ("core/mutations.py", "serializers.py")
_GRAPHQL = "config/graphql"
_CARRY_OUT = {"award", "cancel", "create", "delete", "restore", "revoke", "update"}

# What looks like a question and decides nothing here.
ANSWERED_ELSEWHERE = {
    # Fields of an answer.
    f"{_GRAPHQL}/authority_pack_api.py::_to_graphql": [
        "activation_error",
        "can_install",
        "can_publish",
        "validation_error",
    ],
    f"{_GRAPHQL}/corpus_memory_api.py::_memory": ["can_edit"],
    f"{_GRAPHQL}/smart_label_mutations.py::_mutate_SmartLabelListMutation": ["can_add"],
    f"{_GRAPHQL}/smart_label_mutations.py"
    "::_mutate_SmartLabelSearchOrCreateMutation": ["can_read_set"],
    # About the embedder. The update asks who changes it.
    f"{_GRAPHQL}/corpus_mutations.py::_mutate_UpdateCorpusMutation": [
        "embedder_change_error"
    ],
    f"{_GRAPHQL}/serializers.py::validate_preferred_embedder": ["embedder_error"],
    # A serializer asks a service about the fields that it writes.
    f"{_GRAPHQL}/serializers.py::validate_label_set": ["label_set_error"],
    f"{_GRAPHQL}/serializers.py::validate_annotation_label": ["can_use"],
}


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
        ANSWERED_ELSEWHERE,
        modules,
        access_decisions,
        "Put the question into the method of the service that does the work, and return "
        "a ServiceResult",
    )


def _rules_of_services() -> set[str]:
    """What ``explain_access`` asks the services, without what carries something out."""
    load_service_rules()
    return {
        name
        for rules in SERVICE_RULES.values()
        for rule in rules.values()
        if (name := rule.decided_by.rpartition("::")[2])[0] != "_"
        and name.partition("_")[0] not in _CARRY_OUT
    }


def test_the_guard_knows_every_question_of_a_service():
    questions = {name for name in vars(BaseService) if not name.startswith("_")}
    questions -= {"clamp_pagination", "log_action"}
    questions |= _rules_of_services()
    unknown = [
        name
        for name in sorted(questions)
        if not list(access_decisions(f"def f():\n    Service.{name}(row, user)"))
    ]
    assert not unknown, f"Add these to architecture_audit.py::_DECISIONS: {unknown}"


@pytest.mark.parametrize(
    "body, found",
    [
        ("BaseService.get_or_none(Corpus, pk, user)", ["get_or_none"]),
        ("CorpusService.filter_visible(Corpus, user)", ["filter_visible"]),
        ("corpus.user_can(user, P.UPDATE)", ["user_can"]),
        ("owns(user, corpus, P.UPDATE)", ["owns"]),
        ("user.is_superuser", ["is_superuser"]),
        ("CorpusService.update(user, pk, title=title)", []),
        ("look = BaseService.get_or_none", ["get_or_none"]),
        ("partial(may, user, corpus)", ["may"]),
        ("authorization.may(user, corpus, P.UPDATE)", ["authorization", "may"]),
        ("roles.owns(user, corpus, P.UPDATE)", ["owns", "roles"]),
        ("services.authorization.roles.owns(user)", ["authorization", "owns"]),
        ("BaseService.retrieval_documents(user)", ["retrieval_documents"]),
        ("user.has_perm('corpuses.update_corpus')", ["has_perm"]),
        ("administers_authorities(user, Row, P.UPDATE)", ["administers_authorities"]),
        ("ExtractService.editable_column(user, pk)", ["editable_column"]),
        ("ExtractService.corpus_to_run_in(user, pk)", ["corpus_to_run_in"]),
        ("AgentConfigurationService.get_agent_by_id(user, pk)", ["get_agent_by_id"]),
        ("CorpusActionService.start_or_refuse(user, row)", ["start_or_refuse"]),
        ("ImportDestinationService.destination(user, pk)", ["destination"]),
    ],
)
def test_the_guard_sees(body, found):
    source = (
        "import opencontractserver.shared.services.authorization.roles as roles\n"
        "from opencontractserver.shared.services import authorization\n"
        "from opencontractserver.shared.services.authorization import may\n"
        "from opencontractserver.shared.services.authorization.roles import owns\n"
        "from opencontractserver.enrichment.services.authority_permissions import (\n"
        "    administers_authorities,\n"
        ")\n"
        f"def mutate(user, pk):\n    {body}"
    )
    assert sorted(what for _, _, what in access_decisions(source)) == found

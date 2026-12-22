"""Agents service-layer package.

Re-exports the public services so callers import a stable path::

    from opencontractserver.agents.services import AgentConfigurationService

Phase 5 of the service-layer centralization roadmap — see
``docs/refactor_plans/2026-05-19-service-layer-centralization-design.md``.
"""

from opencontractserver.agents.services.agent_action_result_service import (
    AgentActionResultService,
)
from opencontractserver.agents.services.agent_configuration_service import (
    AgentConfigurationService,
)
from opencontractserver.agents.services.corpus_memory_service import (
    CorpusMemoryService,
)

__all__ = [
    "AgentActionResultService",
    "AgentConfigurationService",
    "CorpusMemoryService",
]

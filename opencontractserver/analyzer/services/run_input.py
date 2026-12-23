"""What a caller may pass to an analyzer it starts."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from opencontractserver.constants.tools import ANALYSIS_INPUT_DATA_RESERVED_KEYS
from opencontractserver.enrichment.constants import ENRICHMENT_ANALYZER_TASK
from opencontractserver.enrichment.services.authority_permissions import (
    LLM_TIER_DENIED,
    may_use_llm_tier,
)

if TYPE_CHECKING:
    from opencontractserver.analyzer.models import Analyzer
    from opencontractserver.shared.services.authorization.corpus_actions import (
        RunScope,
    )

logger = logging.getLogger(__name__)


def vetted_run_input(
    user: Any,
    analyzer: Analyzer,
    data: dict[str, Any] | None,
    run_scope: RunScope | None = None,
) -> dict[str, Any] | None:
    """Return ``data`` as it may reach the analyzer's task, or raise ``ValueError``.

    ``run_task_name_analyzer`` spreads the input into the task's arguments, so
    names that carry the run's own scope are dropped. Options that need a right
    of their own are refused here, whichever surface started the run. The error
    is not a ``PermissionError``: that would end an agent's chat, and the caller
    can start the run again without the option. ``run_scope`` is set when an
    unattended agent starts the run.
    """
    if not data:
        return None
    if not isinstance(data, dict):
        raise ValueError("The analyzer input must be an object of named options.")
    if analyzer.task_name == ENRICHMENT_ANALYZER_TASK and not may_use_llm_tier(
        user, data.get("use_llm"), run_scope
    ):
        raise ValueError(LLM_TIER_DENIED)
    reserved = ANALYSIS_INPUT_DATA_RESERVED_KEYS.intersection(data)
    if reserved:
        logger.warning(
            "vetted_run_input stripped reserved keys for analyzer %s: %s",
            analyzer.pk,
            sorted(reserved),
        )
    return {key: value for key, value in data.items() if key not in reserved}

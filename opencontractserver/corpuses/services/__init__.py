"""Corpus-scoped service layer.

Segmented services for corpus-scoped object access and permissioning, split
out of the former ``corpus_objs_service.py`` monolith (issue #1716,
service-layer centralization Phase 2 — see
``docs/refactor_plans/2026-05-21-service-layer-phase2-corpus-services-plan.md``).
Each service inherits :class:`opencontractserver.shared.services.base.BaseService`.

- :class:`~opencontractserver.corpuses.services.folders.FolderCRUDService`
  — folder CRUD, the folder tree, search, and bulk structure creation.
- :class:`~opencontractserver.corpuses.services.folder_documents.FolderDocumentService`
  — document-in-folder placement, listing, and counts.
- :class:`~opencontractserver.corpuses.services.corpus_actions.CorpusActionService`
  — making and changing corpus actions, and running them by hand on one document
  or all of them.
- :class:`~opencontractserver.corpuses.services.corpus_documents.CorpusDocumentService`
  — document-in-corpus reads / writes and corpus membership.
- :class:`~opencontractserver.corpuses.services.corpus_groups.CorpusGroupService`
  — corpus-group CRUD + call-time member-corpus resolution for
  cross-corpus retrieval (issue #2056).
- :class:`~opencontractserver.corpuses.services.corpus_service.CorpusService`
  — Corpus-row CRUD: delete, visibility, forks, the embedder, and description
  versioning.
- :class:`~opencontractserver.corpuses.services.corpus_category_service.CorpusCategoryService`
  — CRUD for the runtime-configurable corpus category (tag) set.
- :class:`~opencontractserver.corpuses.services.lifecycle.DocumentLifecycleService`
  — soft-delete / restore / trash.
- :class:`~opencontractserver.corpuses.services.visibility.CorpusVisibilityService`
  — what becomes public with a corpus, and what goes back when it is closed.
- :class:`~opencontractserver.corpuses.services.paths.CorpusPathService`
  — low-level :class:`DocumentPath` disambiguation internals.

Import the specific service you need from this package::

    from opencontractserver.corpuses.services import FolderCRUDService
"""

from opencontractserver.corpuses.services.corpus_actions import (
    BatchRunSummary,
    CorpusActionService,
)
from opencontractserver.corpuses.services.corpus_category_service import (
    CorpusCategoryService,
)
from opencontractserver.corpuses.services.corpus_documents import (
    CorpusDocumentService,
)
from opencontractserver.corpuses.services.corpus_groups import CorpusGroupService
from opencontractserver.corpuses.services.corpus_service import CorpusService
from opencontractserver.corpuses.services.folder_documents import (
    FolderDocumentService,
)
from opencontractserver.corpuses.services.folders import FolderCRUDService
from opencontractserver.corpuses.services.intelligence_setup import (
    CorpusIntelligenceSetupService,
    IntelligenceSetupStatus,
    IntelligenceSetupSummary,
)
from opencontractserver.corpuses.services.lifecycle import DocumentLifecycleService
from opencontractserver.corpuses.services.paths import CorpusPathService
from opencontractserver.corpuses.services.visibility import CorpusVisibilityService
from opencontractserver.corpuses.services.votes import CorpusVoteService
from opencontractserver.corpuses.services.workspace import WorkspaceService

__all__ = [
    "BatchRunSummary",
    "CorpusIntelligenceSetupService",
    "IntelligenceSetupStatus",
    "IntelligenceSetupSummary",
    "CorpusActionService",
    "CorpusCategoryService",
    "FolderCRUDService",
    "FolderDocumentService",
    "CorpusDocumentService",
    "CorpusGroupService",
    "CorpusService",
    "DocumentLifecycleService",
    "CorpusPathService",
    "CorpusVisibilityService",
    "CorpusVoteService",
    "WorkspaceService",
]

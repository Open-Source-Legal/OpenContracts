"""Annotation-app service package.

Re-exports the public services so callers import a stable path::

    from opencontractserver.annotations.services import AnnotationService

Phase 3 of the service-layer centralization roadmap — see
``docs/refactor_plans/2026-05-19-service-layer-centralization-design.md``.
"""

from opencontractserver.annotations.services.annotation_service import (
    AnnotationService,
)
from opencontractserver.annotations.services.geographic_service import (
    BBox,
    GeographicAnnotationService,
    GeographicPin,
)
from opencontractserver.annotations.services.label_service import LabelService
from opencontractserver.annotations.services.note_service import NoteService
from opencontractserver.annotations.services.relationship_service import (
    RelationshipEdit,
    RelationshipService,
)

__all__ = [
    "AnnotationService",
    "BBox",
    "GeographicAnnotationService",
    "GeographicPin",
    "LabelService",
    "NoteService",
    "RelationshipEdit",
    "RelationshipService",
]

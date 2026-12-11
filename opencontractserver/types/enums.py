"""Enumerations.

``LabelType`` and ``ContentModality`` appear in the JSON representations of
the data model, so they are declared in the ``contract-data-model`` package
and re-exported here (see ``opencontractserver/types/dicts.py``). The others
are server concerns and are declared here.
"""

import enum

from contract_data_model import ContentModality, LabelType

__all__ = [
    "AnnotationFilterMode",
    "ContentModality",
    "ExportType",
    "JobStatus",
    "LabelType",
    "OpenContractsEnum",
    "PermissionTypes",
]


class OpenContractsEnum(str, enum.Enum):
    @classmethod
    def choices(cls):
        return [(key.value, key.name) for key in cls]


class ExportType(OpenContractsEnum):
    LANGCHAIN = "LANGCHAIN"
    OPEN_CONTRACTS = "OPEN_CONTRACTS"
    OPEN_CONTRACTS_V2 = "OPEN_CONTRACTS_V2"
    FUNSD = "FUNSD"


class JobStatus(str, enum.Enum):
    CREATED = "CREATED"
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"

    @classmethod
    def choices(cls):
        return [(key, key) for key in cls]


class PermissionTypes(str, enum.Enum):
    CREATE = "CREATE"
    READ = "READ"
    EDIT = "EDIT"
    UPDATE = "UPDATE"
    DELETE = "DELETE"
    COMMENT = "COMMENT"
    PERMISSION = "PERMISSION"
    PUBLISH = "PUBLISH"
    CRUD = "CRUD"
    ALL = "ALL"


# str-mixin (like every sibling enum here) so a member and its string value
# compare equal: the GraphQL/Celery boundaries deliver the value as a plain
# string while in-process callers pass the member, and both must hit the same
# branches in build_label_lookups / build_document_export (issue #1868).
class AnnotationFilterMode(str, enum.Enum):
    CORPUS_LABELSET_ONLY = "CORPUS_LABELSET_ONLY"
    CORPUS_LABELSET_PLUS_ANALYSES = "CORPUS_LABELSET_PLUS_ANALYSES"
    ANALYSES_ONLY = "ANALYSES_ONLY"

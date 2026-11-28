"""API-agnostic data model.

Every :class:`~oc_extract.sources.base.DocumentSource` translates its wire
format into these types, so the engine, tools and writers never see GraphQL
(or any other transport) shapes. Field names follow the OpenContracts server
models (``Fieldset`` / ``Column`` / ``Annotation`` / ``Document``) in
snake_case.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from oc_extract.constants import DEFAULT_EXTRACT_TASK_NAME, RECORD_SCHEMA_VERSION


class Annotation(BaseModel):
    """A span of a document: structural (parser output) or user/analyzer made.

    ``parent_id`` links annotations into the hierarchy the agent traverses
    (section → subsection → paragraph). ``char_start`` / ``char_end`` are
    offsets into the document text when the source knows them; the
    :class:`~oc_extract.index.DocumentIndex` locates the rest itself.
    """

    model_config = ConfigDict(frozen=True)

    id: str
    raw_text: str = ""
    page: int = 0
    structural: bool = False
    label: str | None = None
    label_type: str | None = None
    annotation_type: str | None = None
    parent_id: str | None = None
    long_description: str | None = None
    char_start: int | None = None
    char_end: int | None = None


class Document(BaseModel):
    """A document visible to the caller."""

    model_config = ConfigDict(frozen=True)

    id: str
    title: str | None = None
    file_type: str | None = None
    page_count: int | None = None
    #: Where the plain-text extract lives (``Document.txtExtractFile``).
    text_url: str | None = None


class Column(BaseModel):
    """One configured field of a fieldset (server: ``extracts.models.Column``)."""

    model_config = ConfigDict(frozen=True)

    id: str
    name: str
    query: str | None = None
    match_text: str | None = None
    must_contain_text: str | None = None
    limit_to_label: str | None = None
    instructions: str | None = None
    output_type: str = "str"
    extract_is_list: bool = False
    is_manual_entry: bool = False
    task_name: str = DEFAULT_EXTRACT_TASK_NAME
    display_order: int = 0


class Fieldset(BaseModel):
    """A named group of columns (server: ``extracts.models.Fieldset``)."""

    model_config = ConfigDict(frozen=True)

    id: str
    name: str
    description: str = ""
    columns: tuple[Column, ...] = ()


class ExtractTarget(BaseModel):
    """What an existing server-side ``Extract`` points at."""

    model_config = ConfigDict(frozen=True)

    id: str
    name: str
    fieldset_id: str
    corpus_id: str | None = None
    documents: tuple[Document, ...] = ()


class SkipReason(str, Enum):
    """Why a column is not run by this package."""

    MANUAL_ENTRY = "manual_entry"
    CUSTOM_TASK = "custom_task"
    NO_PROMPT = "no_prompt"


class ExtractionStatus(str, Enum):
    """Outcome of one (document, column) cell."""

    COMPLETED = "completed"
    #: The agent searched and explicitly committed to "not in this document".
    NOT_FOUND = "not_found"
    FAILED = "failed"


#: Statuses that a ``--resume`` run treats as done.
SETTLED_STATUSES = frozenset({ExtractionStatus.COMPLETED, ExtractionStatus.NOT_FOUND})


class GroundedSpan(BaseModel):
    """Where an extracted string was found in the document text."""

    query_text: str
    matched_text: str
    char_start: int
    char_end: int
    match_type: str
    match_quality: float
    #: Most specific annotations that contain the match.
    annotation_ids: list[str] = Field(default_factory=list)


class TokenUsage(BaseModel):
    """Aggregate model usage for one cell."""

    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


class ExtractionRecord(BaseModel):
    """One JSONL line: the value of one column for one document."""

    schema_version: int = RECORD_SCHEMA_VERSION
    fieldset_id: str
    column_id: str
    column_name: str
    document_id: str
    document_title: str | None = None
    status: ExtractionStatus
    data: Any = None
    output_type: str
    extract_is_list: bool = False
    #: Annotation ids the agent's tools surfaced while answering — the
    #: citation signal (server: ``Datacell.sources``).
    sources: list[str] = Field(default_factory=list)
    grounding: list[GroundedSpan] = Field(default_factory=list)
    failure_mode: str | None = None
    error: str | None = None
    model: str | None = None
    usage: TokenUsage = Field(default_factory=TokenUsage)
    started_at: datetime
    completed_at: datetime
    #: Full pydantic-ai message history; only present with ``include_llm_log``.
    llm_call_log: list[Any] | None = None

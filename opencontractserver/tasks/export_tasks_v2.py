"""
Export tasks for V2/V3 corpus export format.

Handles comprehensive export including:
- All V1 features (documents, annotations, labels)
- Structural annotation sets
- Corpus folders
- DocumentPath version trees
- Relationships
- Agent configurations
- Conversations and messages (optional)

V3 (current emit, schema 3.0): the corpus description rides in
``annotated_docs`` as the Readme.CAML Document, so the legacy
``md_description`` / ``md_description_revisions`` top-level keys are
dropped (see spec §4.8). The import side still accepts V2 archives via a
back-compat shim that synthesises a Readme.CAML Document from those keys.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import zipfile
from collections.abc import Mapping
from pathlib import PurePosixPath
from tempfile import SpooledTemporaryFile
from typing import IO, TYPE_CHECKING, cast

from celery import shared_task

from opencontractserver.annotations.models import StructuralAnnotationSet
from opencontractserver.constants.zip_export import get_export_spool_max_size_bytes
from opencontractserver.corpuses.models import Corpus
from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization.corpuses import readable_paths
from opencontractserver.tasks.export_tasks import finalize_export
from opencontractserver.types import dicts
from opencontractserver.types.dicts import (
    ChatMessageExport,
    ConversationExport,
    MessageVoteExport,
    OpenContractCorpusV2Type,
    OpenContractDocExport,
    OpenContractsExportDataJsonPythonTypeV3,
    StructuralAnnotationSetExport,
)
from opencontractserver.types.enums import AnnotationFilterMode
from opencontractserver.users.services.exports import UserExportService
from opencontractserver.utils.etl import build_document_export, build_label_lookups
from opencontractserver.utils.export_v2 import (
    Exported,
    document_refs,
    package_action_trail,
    package_agent_config,
    package_conversations,
    package_corpus_folders,
    package_document_paths,
    package_ingestion_sources,
    package_metadata_schema,
    package_relationships,
    package_structural_annotation_set,
)
from opencontractserver.utils.packaging import (
    package_corpus_for_export,
    package_label_set_for_export,
)
from opencontractserver.utils.text import only_alphanumeric_chars

if TYPE_CHECKING:
    from opencontractserver.users.models import User as UserModel

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)

_PUBLISHER_SOURCE_FIELDS = frozenset(
    {
        "publisher_source_member",
        "publisher_source_content_hash",
        "publisher_source_mime_type",
        "publisher_source_packaging",
    }
)
_PUBLISHER_SOURCE_PACKAGING = frozenset({"document", "sidecar"})
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MIME_RE = re.compile(r"^[^/\s]+/[^/\s]+$")


def _publisher_source_for_export(
    *,
    document,
    doc_filename: str,
    doc_export_data: Mapping,
    document_bytes: bytes | None,
) -> tuple[str, bytes] | None:
    """Validate and return a raw publisher sidecar for ordinary V3 export."""

    custom_meta = doc_export_data.get("custom_meta")
    if custom_meta is None:
        return None
    if not isinstance(custom_meta, dict):
        raise ValueError("document custom_meta must be a JSON object")
    present = _PUBLISHER_SOURCE_FIELDS.intersection(custom_meta)
    if not present:
        return None
    missing = _PUBLISHER_SOURCE_FIELDS - present
    if missing:
        raise ValueError(
            f"publisher source metadata is incomplete; missing {sorted(missing)}"
        )

    member = custom_meta["publisher_source_member"]
    expected_hash = custom_meta["publisher_source_content_hash"]
    mime_type = custom_meta["publisher_source_mime_type"]
    packaging = custom_meta["publisher_source_packaging"]
    if not isinstance(member, str) or not _safe_publisher_source_member(member):
        raise ValueError("publisher_source_member is not a safe ZIP member")
    if (
        not isinstance(expected_hash, str)
        or _SHA256_RE.fullmatch(expected_hash) is None
    ):
        raise ValueError(
            "publisher_source_content_hash must be a lowercase SHA-256 digest"
        )
    if not isinstance(mime_type, str) or _MIME_RE.fullmatch(mime_type) is None:
        raise ValueError("publisher_source_mime_type must be a valid MIME type")
    if packaging not in _PUBLISHER_SOURCE_PACKAGING:
        raise ValueError("publisher_source_packaging must be 'document' or 'sidecar'")

    if packaging == "document":
        if not document_bytes:
            raise ValueError("document publisher source has no exportable bytes")
        observed_hash = hashlib.sha256(document_bytes).hexdigest()
        if observed_hash != expected_hash:
            raise ValueError(
                "publisher_source_content_hash does not match document bytes"
            )
        if document.file_type != mime_type:
            raise ValueError(
                "publisher_source_mime_type does not match document file_type"
            )
        # ZIP member names are archive-local. Storage can safely rename a file
        # after import, so bind the re-exported contract to its new member.
        custom_meta["publisher_source_member"] = doc_filename
        return None

    if member == doc_filename:
        raise ValueError(
            "sidecar publisher-source packaging must reference a distinct ZIP member"
        )
    if not document.original_file:
        raise ValueError("publisher source sidecar has no Document.original_file")
    if document.original_file_type != mime_type:
        raise ValueError(
            "publisher_source_mime_type does not match Document.original_file_type"
        )
    try:
        with document.original_file.open("rb") as source_file:
            content = source_file.read()
    except (OSError, ValueError) as exc:
        raise ValueError("publisher source sidecar could not be read") from exc
    if not content:
        raise ValueError("publisher source sidecar is empty")
    observed_hash = hashlib.sha256(content).hexdigest()
    if observed_hash != expected_hash:
        raise ValueError(
            "publisher_source_content_hash does not match Document.original_file"
        )
    return member, content


def _safe_publisher_source_member(value: str) -> bool:
    if not value or "\x00" in value or "\\" in value:
        return False
    path = PurePosixPath(value)
    return (
        not path.is_absolute()
        and value == path.as_posix()
        and all(part not in {"", ".", ".."} for part in path.parts)
        and value != "data.json"
    )


def build_corpus_v2_zip(
    corpus_pk: int,
    user_for_visibility: UserModel,
    include_conversations: bool = False,
    include_action_trail: bool = False,
    action_trail_limit: int = 1000,
    analysis_pk_list: list[int] | None = None,
    annotation_filter_mode: AnnotationFilterMode = AnnotationFilterMode.CORPUS_LABELSET_ONLY,
    exported: Exported | None = None,
) -> IO[bytes]:
    """
    Build a V2 corpus export ZIP and return its bytes via a spooled buffer.

    No ``UserExport`` row is created or modified — callers that want to
    persist the archive should pair this with ``finalize_export``.  Fork
    uses this directly to round-trip a corpus through the import pipeline
    without touching ``UserExport`` at all.

    Memory characteristic: the underlying buffer is a
    :class:`tempfile.SpooledTemporaryFile` that keeps small archives entirely
    in heap memory and transparently rolls over to an on-disk temp file once
    it exceeds :data:`EXPORT_SPOOL_MAX_SIZE_BYTES`. This bounds peak heap
    usage on large corpora (which embed every document's PDF bytes) without
    forcing small exports to touch disk. **Caller owns the returned buffer's
    lifetime** — close it (or use it as a context manager) once the
    downstream consumer is done reading.

    Args:
        corpus_pk: Corpus to export.
        user_for_visibility: Requester for corpus, source and conversation access.
        include_conversations, include_action_trail, action_trail_limit,
        analysis_pk_list, annotation_filter_mode: same semantics as
            ``package_corpus_export_v2``.
        exported: Takes the IDs of what is in the archive.

    Returns:
        A seekable binary file-like buffer positioned at offset 0, ready
        to read.

    Raises:
        RuntimeError: if corpus or label set packaging fails.
    """
    corpus = BaseService.get_or_none(Corpus, corpus_pk, user_for_visibility)
    if corpus is None:
        raise Corpus.DoesNotExist("Corpus matching query does not exist.")
    if exported is None:
        exported = Exported()
    exported.label_set = corpus.label_set_id

    # Build label lookups (V1 compatibility)
    label_lookups = build_label_lookups(
        user=user_for_visibility,
        corpus_id=corpus_pk,
        analysis_ids=analysis_pk_list,
        annotation_filter_mode=annotation_filter_mode,
    )

    # Active documents via DocumentPath
    active_doc_paths = readable_paths(user_for_visibility, corpus.pk).select_related(
        "document"
    )

    filed = [dp.document for dp in active_doc_paths]
    documents = list(dict.fromkeys(filed))  # One can have two paths.

    # Read the spool threshold at call time so ``@override_settings`` in
    # tests (and any runtime settings change) actually takes effect.
    output_bytes: IO[bytes] = SpooledTemporaryFile(
        max_size=get_export_spool_max_size_bytes(), mode="w+b"
    )
    zip_file = zipfile.ZipFile(output_bytes, mode="w", compression=zipfile.ZIP_DEFLATED)

    # ===== PART 1: Documents (V1 compatible) =====
    annotated_docs: dict[str, OpenContractDocExport] = {}
    structural_sets_seen: set[StructuralAnnotationSet] = set()
    publisher_source_sidecars: dict[str, bytes] = {}

    for doc in documents:
        logger.info("Exporting document %s", doc.id)

        (
            doc_filename,
            pdf_base64,
            doc_export_data,
            _,
            _,
        ) = build_document_export(
            user=user_for_visibility,
            label_lookups=label_lookups,
            doc_id=doc.id,
            corpus_id=corpus_pk,
            analysis_ids=analysis_pk_list,
            annotation_filter_mode=annotation_filter_mode,
        )

        if not doc_filename or not doc_export_data:
            logger.warning("Skipping document %s - export failed", doc.id)
            continue
        while doc_filename in annotated_docs:
            # Copies of one document share its file, and its name.
            doc_filename = f"{doc.pk}_{doc_filename}"

        if doc.structural_annotation_set:
            doc_export_data["structural_set_hash"] = (
                doc.structural_annotation_set.content_hash
            )
            structural_sets_seen.add(doc.structural_annotation_set)

        decoded_file_data = (
            base64.decodebytes(pdf_base64.encode("utf-8")) if pdf_base64 else None
        )
        if decoded_file_data is not None:
            zip_file.writestr(doc_filename, decoded_file_data)

        publisher_sidecar = _publisher_source_for_export(
            document=doc,
            doc_filename=doc_filename,
            doc_export_data=doc_export_data,
            document_bytes=decoded_file_data,
        )
        if publisher_sidecar is not None:
            source_member, source_bytes = publisher_sidecar
            prior_source = publisher_source_sidecars.get(source_member)
            if prior_source is not None and prior_source != source_bytes:
                raise ValueError(
                    f"publisher source member {source_member!r} has conflicting "
                    "contents"
                )
            publisher_source_sidecars[source_member] = source_bytes

        annotated_docs[doc_filename] = doc_export_data
        exported.documents[doc.pk] = doc_filename

    refs = document_refs(filed, exported.documents)

    source_document_collisions = set(publisher_source_sidecars).intersection(
        annotated_docs
    )
    if source_document_collisions:
        raise ValueError(
            "publisher source sidecar collides with annotated document member(s): "
            f"{sorted(source_document_collisions)}"
        )
    for source_member in sorted(publisher_source_sidecars):
        zip_file.writestr(
            source_member,
            publisher_source_sidecars[source_member],
        )

    # ===== PART 2: Structural annotation sets =====
    structural_annotation_sets: dict[str, StructuralAnnotationSetExport] = {}
    for struct_set in structural_sets_seen:
        logger.info("Exporting structural set %s", struct_set.content_hash)
        struct_export = package_structural_annotation_set(
            struct_set, corpus_id=corpus.pk
        )
        if struct_export:
            structural_annotation_sets[struct_set.content_hash] = struct_export

    # ===== PART 3: Corpus metadata (V2 enhanced) =====
    _corpus_export = package_corpus_for_export(
        corpus, user=user_for_visibility, v2_format=True
    )
    if _corpus_export is None:
        raise RuntimeError(
            f"Failed to package corpus for V2 export of corpus {corpus_pk}"
        )
    corpus_export = cast(OpenContractCorpusV2Type, _corpus_export)

    label_set_export = package_label_set_for_export(corpus, user=user_for_visibility)
    if label_set_export is None:
        raise RuntimeError(
            f"Failed to package label set for V2 export of corpus {corpus_pk}"
        )

    # ===== PART 4: Folders =====
    folders_export = package_corpus_folders(corpus, user=user_for_visibility)

    # ===== PART 5: DocumentPath trees + ingestion sources =====
    document_paths_export = package_document_paths(
        corpus, user=user_for_visibility, refs=refs
    )
    ingestion_sources_export = package_ingestion_sources(
        corpus, user=user_for_visibility
    )

    # ===== PART 6: Relationships =====
    exported_ids = {
        str(annot["id"])
        for doc_data in annotated_docs.values()
        for annot in doc_data["labelled_text"]
    }
    exported_ids.update(
        str(annot["id"])
        for shared in structural_annotation_sets.values()
        for annot in shared["structural_annotations"]
    )
    relationships_export = package_relationships(
        corpus,
        exported_ids,
        user_for_visibility,
        analysis_pk_list,
        annotation_filter_mode,
    )

    # ===== PART 7: Agent config =====
    agent_config_export = package_agent_config(corpus)

    # ===== PART 8: Manual metadata schema =====
    #
    # V3 drops the legacy ``md_description`` / ``md_description_revisions``
    # top-level fields: the Readme.CAML Document rides in ``annotated_docs``
    # like every other Document, and revisions are version-tree siblings —
    # see spec §4.8 of the Canonical-CAML refactor.
    metadata_schema_export = package_metadata_schema(
        corpus, user=user_for_visibility, refs=refs
    )

    # ===== PART 10: Conversations (optional) =====
    conversations_export: list[ConversationExport] = []
    messages_export: list[ChatMessageExport] = []
    votes_export: list[MessageVoteExport] = []

    if include_conversations:
        logger.info("Including conversations in export")
        conversations_export, messages_export, votes_export = package_conversations(
            corpus,
            document_ids=list(refs),
            user=user_for_visibility,
            refs=refs,
        )

    # ===== PART 11: Action trail (optional) =====
    # NOTE: action-trail import is not yet implemented on the import side
    # (see opencontractserver/tasks/import_tasks_v2.py and docs/architecture/
    # corpus_export_import_v2.md). The exported payload is included for
    # diagnostic/audit purposes but is dropped on re-import.
    action_trail_export = None
    if include_action_trail:
        logger.info("Including action trail in export")
        action_trail_export = package_action_trail(
            user=user_for_visibility,
            corpus=corpus,
            include_executions=True,
            execution_limit=action_trail_limit,
        )

    # ===== PART 12: Assemble =====
    export_data: OpenContractsExportDataJsonPythonTypeV3 = {
        "version": "3.0",
        "annotated_docs": annotated_docs,
        "doc_labels": label_lookups["doc_labels"],
        "text_labels": label_lookups["text_labels"],
        "corpus": corpus_export,
        "label_set": label_set_export,
        "structural_annotation_sets": structural_annotation_sets,
        "folders": folders_export,
        "document_paths": document_paths_export,
        "relationships": relationships_export,
        "agent_config": agent_config_export,
        "post_processors": corpus.post_processors or [],
        "ingestion_sources": ingestion_sources_export,
    }

    if include_conversations:
        export_data["conversations"] = conversations_export
        export_data["messages"] = messages_export
        export_data["message_votes"] = votes_export

    if metadata_schema_export is not None:
        export_data["metadata_schema"] = metadata_schema_export

    if include_action_trail and action_trail_export:
        export_data["action_trail"] = action_trail_export

    # Supply shared message fields and any missing span text on the wire.
    json_str = json.dumps(dicts.normalize_archive(export_data), indent=2) + "\n"
    zip_file.writestr("data.json", json_str.encode("utf-8"))
    zip_file.close()

    output_bytes.seek(0)
    return output_bytes


@shared_task
def package_corpus_export_v2(
    export_id: int,
    corpus_pk: int,
    include_conversations: bool = False,
    include_action_trail: bool = False,
    action_trail_limit: int = 1000,
    analysis_pk_list: list[int] | None = None,
    annotation_filter_mode: AnnotationFilterMode = AnnotationFilterMode.CORPUS_LABELSET_ONLY,
) -> None:
    """
    Package a complete V2 corpus export into a ``UserExport`` row.

    Thin orchestration wrapper around :func:`build_corpus_v2_zip` and
    :func:`finalize_export`; all the actual serialization work lives in
    the helper so fork (and any other in-process caller) can reuse it
    without touching ``UserExport``.

    Args:
        export_id: UserExport ID to store result.
        corpus_pk: Corpus ID to export.
        include_conversations: Whether to include conversations/messages.
        include_action_trail: Whether to include action execution history.
        action_trail_limit: Max number of executions to include.
        analysis_pk_list: Optional list of analysis IDs to filter annotations.
        annotation_filter_mode: How to filter annotations.
    """
    try:
        logger.info("Starting V2 export for corpus %s", corpus_pk)

        export, corpus = UserExportService.get_corpus_context(export_id, corpus_pk)

        with build_corpus_v2_zip(
            corpus_pk=corpus.pk,
            user_for_visibility=export.creator,
            include_conversations=include_conversations,
            include_action_trail=include_action_trail,
            action_trail_limit=action_trail_limit,
            analysis_pk_list=analysis_pk_list,
            annotation_filter_mode=annotation_filter_mode,
        ) as output_bytes:
            finalize_export(
                export.pk,
                f"{only_alphanumeric_chars(corpus.title)}_EXPORT_V2.zip",
                output_bytes,
                corpus.title,
            )
        logger.info("V2 export %s completed successfully", export_id)

    except Exception as e:
        logger.error("Error in V2 export for corpus %s: %s", corpus_pk, e)
        UserExportService.record_failure(export_id, e)
        raise

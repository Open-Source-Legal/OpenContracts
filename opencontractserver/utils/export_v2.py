"""
Export utilities for V2/V3 corpus export format.

Handles export of features added since the original export design:
- Structural annotation sets
- Corpus folders hierarchy
- DocumentPath version trees
- Relationships
- Agent configurations
- Conversations and messages (optional)

V3 (current emit) drops the legacy top-level ``md_description`` /
``md_description_revisions`` fields; the corpus description rides in
``annotated_docs`` as the Readme.CAML Document. See
``opencontractserver/tasks/export_tasks_v2.py`` for the assembled payload.
"""

from __future__ import annotations

import json
import logging
import os
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import cast

from django.db.models import Q

from opencontractserver.annotations.compact_json import compact_annotation_json
from opencontractserver.annotations.models import Relationship
from opencontractserver.annotations.services.annotation_service import AnnotationService
from opencontractserver.corpuses.models import Corpus, CorpusFolder
from opencontractserver.corpuses.services.corpus_actions import CorpusActionService
from opencontractserver.corpuses.services.folders import FolderCRUDService
from opencontractserver.documents.models import Document, IngestionSource
from opencontractserver.extracts.models import Column, Datacell
from opencontractserver.shared.services.authorization.corpuses import readable_paths
from opencontractserver.shared.services.authorization.ethical_walls import fence
from opencontractserver.shared.services.authorization.sources import unwalled_cells
from opencontractserver.shared.services.base import BaseService
from opencontractserver.types.dicts import (
    AgentConfigExport,
    CompactAnnotationJsonType,
    CorpusFolderExport,
    DocumentPathExport,
    IngestionSourceExport,
    ManualColumnExport,
    ManualDatacellExport,
    MetadataSchemaExport,
    OpenContractsAnnotationPythonType,
    OpenContractsRelationshipPythonType,
    PawlsPagePythonType,
    StructuralAnnotationSetExport,
)
from opencontractserver.utils.compact_pawls import expand_pawls_pages
from opencontractserver.utils.files import read_field_file_text

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)


def package_structural_annotation_set(
    structural_set,
    *,
    corpus_id=None,
) -> StructuralAnnotationSetExport | None:
    """
    Package a StructuralAnnotationSet for export.

    Args:
        structural_set: StructuralAnnotationSet instance

    Returns:
        StructuralAnnotationSetExport dict or None if error
    """
    try:
        # Read PAWLS file content. ``expand_pawls_pages`` is a permissive
        # normaliser typed as ``list[dict[str, Any]]``; cast so the
        # TypedDict assignment below stays narrow.
        pawls_content: list[PawlsPagePythonType] = []
        if structural_set.pawls_parse_file:
            with structural_set.pawls_parse_file.open("r") as f:
                pawls_content = cast(
                    list[PawlsPagePythonType], expand_pawls_pages(json.load(f))
                )

        # Read text extract
        txt_content = ""
        if structural_set.txt_extract_file:
            txt_content = read_field_file_text(structural_set.txt_extract_file)

        # Get structural annotations
        structural_annotations: list[OpenContractsAnnotationPythonType] = []
        # Include only shared structure and rows belonging to this corpus.
        scope = Q(corpus__isnull=True) | Q(corpus_id=corpus_id)
        # An import numbers the rows in this order, which is their reading order.
        annotations = (
            structural_set.structural_annotations.filter(
                scope, structural=True, document__isnull=True
            )
            .select_related("annotation_label")
            .order_by("pk")
        )
        annotation_ids = {row.pk for row in annotations}
        for annot in annotations:
            # CompactAnnotationJsonType requires both ``v`` and ``p``; an
            # empty dict would be a structural lie. Emit the canonical
            # empty-compact payload instead so downstream consumers that
            # assume the schema cannot trip on missing keys.
            annotation_json: CompactAnnotationJsonType = (
                cast(CompactAnnotationJsonType, compact_annotation_json(annot.json))
                if annot.json
                else {"v": 2, "p": {}}
            )
            annot_data: OpenContractsAnnotationPythonType = {
                "id": str(annot.id),
                "annotationLabel": (
                    annot.annotation_label.text if annot.annotation_label else ""
                ),
                "rawText": annot.raw_text or "",
                "page": annot.page or 0,
                "annotation_json": annotation_json,
                "parent_id": (
                    str(annot.parent_id) if annot.parent_id in annotation_ids else None
                ),
                "annotation_type": annot.annotation_type or "",
                "structural": True,
            }
            if annot.long_description is not None:
                annot_data["long_description"] = annot.long_description
            # Carry the OC_URL ``link_url`` through round-trip so forked /
            # re-imported corpora keep their clickable targets.
            if annot.link_url:
                annot_data["link_url"] = annot.link_url
            structural_annotations.append(annot_data)

        # Get structural relationships
        structural_relationships: list[OpenContractsRelationshipPythonType] = []
        relationships = structural_set.structural_relationships.filter(
            scope, structural=True, document__isnull=True
        ).order_by("pk")
        for rel in relationships.prefetch_related(
            "source_annotations", "target_annotations"
        ):
            sources = [a.pk for a in rel.source_annotations.all()]
            targets = [a.pk for a in rel.target_annotations.all()]
            if not annotation_ids.issuperset(sources + targets):
                continue
            structural_relationships.append(
                {
                    "id": str(rel.id),
                    "relationshipLabel": (
                        rel.relationship_label.text if rel.relationship_label else ""
                    ),
                    "source_annotation_ids": [str(pk) for pk in sources],
                    "target_annotation_ids": [str(pk) for pk in targets],
                    "structural": True,
                }
            )

        result: StructuralAnnotationSetExport = {
            "content_hash": structural_set.content_hash,
            "parser_name": structural_set.parser_name,
            "parser_version": structural_set.parser_version,
            "page_count": structural_set.page_count,
            "token_count": structural_set.token_count,
            "pawls_file_content": pawls_content,
            "txt_content": txt_content,
            "structural_annotations": structural_annotations,
            "structural_relationships": structural_relationships,
        }
        return result

    except Exception as e:
        logger.error(
            "Error packaging structural annotation set %s: %s",
            structural_set.id,
            e,
        )
        return None


def _exported_folders(corpus, user) -> tuple[list[CorpusFolder], dict[int, str]]:
    """The folders that ``user`` can read, each after its parent, and their paths by ID.

    One in a folder that they cannot read comes at the top, as in the folder list. An
    import tells folders in one place apart by name, so a second one of a name at the top
    gets another name there. Those that are at the top of the corpus keep theirs.
    """
    # Depth-first. ID order would put a folder that was moved under a newer one before it.
    folders = list(
        FolderCRUDService.folders_in(user, corpus.pk).order_by("tree_ordering")
    )
    readable = {folder.pk for folder in folders}
    top = [folder for folder in folders if folder.parent_id not in readable]
    top.sort(key=lambda folder: folder.parent_id is not None)
    taken, seen = {folder.name for folder in top}, set()
    longest = CorpusFolder._meta.get_field("name").max_length
    for folder in top:
        name, number = folder.name, 1
        while folder.name in seen or (number > 1 and folder.name in taken):
            number += 1
            suffix = f" ({number})"
            folder.name = name[: longest - len(suffix)] + suffix
        seen.add(folder.name)
    return folders, FolderCRUDService.folder_paths(
        (row.pk, row.parent_id, row.name) for row in folders
    )


def package_corpus_folders(corpus: Corpus, *, user) -> list[CorpusFolderExport]:
    """
    Package the folders that ``user`` can read, each after its parent.

    An import finds the folder of a document by its path, so ``package_document_paths``
    writes the same ones (``_exported_folders``).

    Args:
        corpus: Corpus instance

    Returns:
        List of CorpusFolderExport dicts
    """
    try:
        folders, paths = _exported_folders(corpus, user)
        return [
            {
                "id": str(folder.pk),
                "name": folder.name,
                "description": folder.description,
                "color": folder.color,
                "icon": folder.icon,
                "tags": folder.tags,
                "is_public": folder.is_public,
                "parent_id": (
                    str(folder.parent_id) if folder.parent_id in paths else None
                ),
                "path": paths[folder.pk],
            }
            for folder in folders
        ]
    except Exception as e:
        logger.error("Error packaging corpus folders for corpus %s: %s", corpus.id, e)
        return []


def _export_paths(corpus, user):
    return readable_paths(user, corpus.pk, own=True)


@dataclass
class Exported:
    """IDs of the originals in an archive, where that itself does not have them."""

    # Each with the name of its file in the archive, which no other one has.
    documents: dict[int, str] = field(default_factory=dict)
    # Also if whoever exports cannot read it, and the archive only has its labels.
    label_set: int | None = None


def document_refs(
    filed: Iterable[Document], names: Mapping[int, str]
) -> dict[int, str]:
    """How an archive names each of its documents, by their IDs.

    ``names`` has the names of their files in the archive, which are unique. The hash is
    stable across systems, but two of them can have the same. ``filed`` has the document
    of each path: to an import, a hash with two paths is one of two documents.
    """
    documents = list(filed)
    hashes = Counter(document.pdf_file_hash for document in documents)
    return {
        document.pk: (
            document.pdf_file_hash
            if document.pdf_file_hash and hashes[document.pdf_file_hash] == 1
            else names[document.pk]
        )
        for document in documents
        if document.pk in names
    }


def document_ref(document: Document, refs: Mapping[int, str] | None = None) -> str:
    """How an archive names a document. The import side keeps all of these forms.

    One that is in the archive has the name that ``document_refs`` gave it. Any other one,
    such as an earlier version, has its hash or the name that its file would have.
    """
    if refs and document.pk in refs:
        return refs[document.pk]
    if document.pdf_file_hash:
        return document.pdf_file_hash
    if document.pdf_file and document.pdf_file.name:
        return os.path.basename(document.pdf_file.name)
    return f"document_{document.pk}.placeholder"


def package_document_paths(
    corpus: Corpus, *, user, refs: Mapping[int, str] | None = None
) -> list[DocumentPathExport]:
    """
    Package DocumentPath version trees for export.

    Historical and deleted paths also require independent document READ.
    Includes ingestion lineage fields when present.

    Args:
        corpus: Corpus instance
        refs: The documents in the archive, see ``document_refs``. A live path of any
            other one is left out.

    Returns:
        List of DocumentPathExport dicts
    """
    paths_export = []

    try:
        sources = BaseService.filter_visible(IngestionSource, user)
        all_paths = (
            _export_paths(corpus, user)
            .select_related("document")
            .order_by("path", "version_number")
        )

        versions = {row.pk: row.version_number for row in all_paths}
        source_names = dict(
            sources.filter(
                pk__in={row.ingestion_source_id for row in all_paths}
            ).values_list("pk", "name")
        )
        _, shown_folders = _exported_folders(corpus, user)
        for doc_path in all_paths:
            live = doc_path.is_current and not doc_path.is_deleted
            if refs is not None and live and doc_path.document_id not in refs:
                continue
            # Get parent version number
            parent_version_number = versions.get(doc_path.parent_id)

            entry: DocumentPathExport = {
                "document_ref": document_ref(doc_path.document, refs),
                "folder_path": shown_folders.get(doc_path.folder_id),
                "path": doc_path.path,
                "version_number": doc_path.version_number,
                "parent_version_number": parent_version_number,
                "is_current": doc_path.is_current,
                "is_deleted": doc_path.is_deleted,
                "created": doc_path.created.isoformat(),
            }

            # Include ingestion lineage fields when present.
            if doc_path.ingestion_source_id in source_names:
                entry["ingestion_source_name"] = source_names[
                    doc_path.ingestion_source_id
                ]
            if doc_path.external_id:
                entry["external_id"] = doc_path.external_id
            if doc_path.ingestion_metadata:
                entry["ingestion_metadata"] = doc_path.ingestion_metadata

            paths_export.append(entry)

    except Exception as e:
        logger.error("Error packaging document paths for corpus %s: %s", corpus.id, e)

    return paths_export


def package_ingestion_sources(corpus: Corpus, *, user) -> list[IngestionSourceExport]:
    """
    Package IngestionSource records referenced by this corpus's DocumentPaths.

    Only exports sources that are actually used by at least one DocumentPath
    in this corpus (not all sources owned by the creator).

    Args:
        corpus: Corpus instance

    Returns:
        List of IngestionSourceExport dicts
    """
    try:
        sources = BaseService.filter_visible(IngestionSource, user).filter(
            pk__in=_export_paths(corpus, user).values("ingestion_source_id")
        )
        return [
            {
                "name": source.name,
                "source_type": source.source_type,
                # Config is intentionally omitted from exports because it may
                # contain credentials (API keys, tokens, connection strings).
                # Importers should reconfigure sources after import.
                "config": {},
                "active": source.active,
            }
            for source in sources
        ]

    except Exception as e:
        logger.error(
            "Error packaging ingestion sources for corpus %s: %s", corpus.id, e
        )
        return []


def package_relationships(
    corpus: Corpus, exported_ids: set[str], user, analysis_ids, annotation_filter_mode
) -> list[OpenContractsRelationshipPythonType]:
    """Include only visible relationships whose endpoints are in this archive."""
    rows = (
        AnnotationService.export_rows(
            Relationship, user, corpus.pk, analysis_ids, annotation_filter_mode
        )
        .select_related("relationship_label")
        .prefetch_related("source_annotations", "target_annotations")
    )
    result: list[OpenContractsRelationshipPythonType] = []
    for rel in rows:
        sources: list[str | int] = [str(a.pk) for a in rel.source_annotations.all()]
        targets: list[str | int] = [str(a.pk) for a in rel.target_annotations.all()]
        if not exported_ids.issuperset(sources) or not exported_ids.issuperset(targets):
            continue
        result.append(
            {
                "id": str(rel.id),
                "relationshipLabel": (
                    rel.relationship_label.text if rel.relationship_label else ""
                ),
                "source_annotation_ids": sources,
                "target_annotation_ids": targets,
                "structural": rel.structural,
            }
        )
    return result


def package_agent_config(corpus: Corpus) -> AgentConfigExport:
    """
    Package agent configuration for export.

    Args:
        corpus: Corpus instance

    Returns:
        AgentConfigExport dict
    """
    return {
        "corpus_agent_instructions": corpus.corpus_agent_instructions,
        "document_agent_instructions": corpus.document_agent_instructions,
    }


def package_conversations(
    corpus: Corpus,
    document_ids: list[int] | None = None,
    *,
    user,
    refs: Mapping[int, str] | None = None,
) -> tuple[list, list, list]:
    """
    Package conversations, messages, and votes for export (optional).

    Includes both corpus-level and document-level conversations.
    Only visible conversations and live messages are exported.

    Args:
        corpus: Corpus instance
        document_ids: List of document IDs in the corpus (for doc-level
            conversations). If None, will be computed from active DocumentPaths.
        user: The exporting user.
        refs: How the archive names its documents, see ``document_refs``.

    Returns:
        Tuple of (conversations, messages, message_votes)
    """

    from opencontractserver.conversations.models import (
        ChatMessage,
        Conversation,
        MessageVote,
    )

    conversations_export = []
    messages_export = []
    votes_export = []

    try:
        paths = readable_paths(user, corpus.pk)
        if document_ids is not None:
            paths = paths.filter(document_id__in=document_ids)
        # Keep conversations with two parents inside both scopes.
        conversations = (
            BaseService.filter_visible(Conversation, user)
            .filter(
                Q(chat_with_corpus=corpus, chat_with_document__isnull=True)
                | (Q(chat_with_corpus=corpus) | Q(chat_with_corpus__isnull=True))
                & Q(chat_with_document_id__in=paths.values("document_id"))
            )
            .select_related("chat_with_document")
        )
        conv_id_map = {}

        for conv in conversations:
            conv_export_id = str(conv.id)
            conv_id_map[conv.id] = conv_export_id

            conversations_export.append(
                {
                    "id": conv_export_id,
                    "title": conv.title or "",
                    "description": conv.description or "",
                    "conversation_type": conv.conversation_type or "chat",
                    "is_public": conv.is_public,
                    "is_locked": conv.is_locked,
                    "is_pinned": conv.is_pinned,
                    "creator_email": "",
                    "created": conv.created_at.isoformat(),
                    "modified": conv.updated_at.isoformat(),
                    # Reference to document (if doc-level conversation)
                    "chat_with_document_id": (
                        str(conv.chat_with_document_id)
                        if conv.chat_with_document_id
                        else None
                    ),
                    # For cross-system re-linking. A document can have no hash.
                    "chat_with_document_hash": (
                        document_ref(conv.chat_with_document, refs)
                        if conv.chat_with_document
                        else None
                    ),
                    # Reference to corpus (always present for corpus-level)
                    "chat_with_corpus": conv.chat_with_corpus_id == corpus.id,
                }
            )

        # Get all messages for these conversations, ordered chronologically
        messages = (
            BaseService.filter_visible(ChatMessage, user)
            .filter(conversation__in=conversations)
            .order_by("created_at")
        )

        msg_id_map = {msg.id: str(msg.id) for msg in messages}
        for msg in messages:
            msg_export_id = msg_id_map[msg.id]

            messages_export.append(
                {
                    "id": msg_export_id,
                    "conversation_id": conv_id_map.get(msg.conversation_id, ""),
                    "content": msg.content or "",
                    "msg_type": msg.msg_type,
                    "state": msg.state,
                    "agent_type": msg.agent_type or None,
                    "data": msg.data,
                    "parent_message_id": (msg_id_map.get(msg.parent_message_id)),
                    "creator_email": "",
                    "created": msg.created_at.isoformat(),
                }
            )

        # Get all votes for these messages
        votes = MessageVote.objects.filter(message__in=messages, creator=user)

        for vote in votes:
            votes_export.append(
                {
                    "message_id": msg_id_map.get(vote.message_id, ""),
                    "vote_type": vote.vote_type or "upvote",
                    "creator_email": "",
                    "created": vote.created_at.isoformat(),
                }
            )

    except Exception as e:
        logger.error("Error packaging conversations for corpus %s: %s", corpus.id, e)

    return conversations_export, messages_export, votes_export


def package_metadata_schema(
    corpus: Corpus, *, user, refs: Mapping[int, str] | None = None
) -> MetadataSchemaExport | None:
    """
    Package a corpus's manual-metadata schema for export.

    Returns ``None`` when the corpus has no attached ``Fieldset``
    (most corpora don't).  Otherwise returns a
    :class:`opencontractserver.types.dicts.MetadataSchemaExport` dict
    containing the fieldset metadata, the manual-entry subset of its
    columns, and every user-entered datacell (``extract__isnull=True``)
    for those columns on the active documents that ``user`` can read.

    The datacells name their documents like :func:`package_document_paths`, so the
    importer can re-link via the same lookup map. ``refs`` has those in the archive,
    see :func:`document_refs`. Values of any other one are left out.
    """
    fieldset = getattr(corpus, "metadata_schema", None)
    if not fieldset:
        return None

    columns_qs = list(
        fieldset.columns.filter(fence(Column, user), is_manual_entry=True).order_by(
            "display_order", "id"
        )
    )
    if not columns_qs:
        # Fieldset with no manual-entry columns — still emit the
        # fieldset so its identity round-trips, but with empty payloads.
        return MetadataSchemaExport(
            fieldset_name=fieldset.name,
            fieldset_description=fieldset.description or "",
            columns=[],
            datacells=[],
        )

    columns_export: list[ManualColumnExport] = [
        {
            "id": str(c.pk),
            "name": c.name,
            "output_type": c.output_type,
            "data_type": c.data_type,
            "validation_config": (
                c.validation_config.copy() if c.validation_config else None
            ),
            "default_value": c.default_value,
            "help_text": c.help_text,
            "display_order": c.display_order,
        }
        for c in columns_qs
    ]

    active_doc_paths = readable_paths(user, corpus.pk).select_related("document")
    if refs is not None:
        active_doc_paths = active_doc_paths.filter(document_id__in=refs)
    doc_ref_by_id = {
        path.document_id: document_ref(path.document, refs) for path in active_doc_paths
    }

    column_ids = [c.pk for c in columns_qs]
    datacells_qs = Datacell.objects.filter(
        unwalled_cells(user),
        column_id__in=column_ids,
        document_id__in=doc_ref_by_id.keys(),
        extract__isnull=True,
    ).select_related("column")

    datacells_export: list[ManualDatacellExport] = []
    for dc in datacells_qs:
        doc_ref = doc_ref_by_id.get(dc.document_id)
        if not doc_ref:
            continue
        datacells_export.append(
            {
                "column_id": str(dc.column_id),
                "document_ref": doc_ref,
                "data": dc.data.copy() if dc.data else None,
                "data_definition": dc.data_definition or "",
            }
        )

    return MetadataSchemaExport(
        fieldset_name=fieldset.name,
        fieldset_description=fieldset.description or "",
        columns=columns_export,
        datacells=datacells_export,
    )


def package_action_trail(
    corpus: Corpus,
    include_executions: bool = True,
    execution_limit: int | None = 1000,
    since=None,
    *,
    user,
):
    """
    Package corpus action trail for export.

    Args:
        corpus: Corpus to export actions for
        include_executions: Whether to include execution history
        execution_limit: Max executions to include (None = unlimited)
        since: Only include executions after this datetime

    Returns:
        ActionTrailExport dict with actions, executions, and stats
    """
    from django.db.models import Count

    from opencontractserver.agents.models import AgentConfiguration
    from opencontractserver.analyzer.models import Analyzer
    from opencontractserver.conversations.models import ChatMessage, Conversation
    from opencontractserver.corpuses.models import CorpusAction, CorpusActionExecution
    from opencontractserver.documents.models import Document
    from opencontractserver.extracts.models import Fieldset

    # Configuration and execution payloads embed linked object identifiers
    # and diagnostics. Require access to the linked resources as well.
    actions = []
    # An editor sees an action to delete it. Its instructions take READ on the action.
    visible_actions = CorpusActionService.setups_shown(
        CorpusAction.objects.all(), user
    ).filter(
        Q(fieldset__isnull=True)
        | Q(fieldset__in=BaseService.filter_visible(Fieldset, user)),
        Q(analyzer__isnull=True)
        | Q(analyzer__in=BaseService.filter_visible(Analyzer, user)),
        Q(agent_config__isnull=True)
        | Q(agent_config__in=BaseService.filter_visible(AgentConfiguration, user)),
        corpus=corpus,
    )
    visible_executions = BaseService.filter_visible(CorpusActionExecution, user).filter(
        Q(document__isnull=True)
        | Q(document__in=BaseService.filter_visible(Document, user)),
        Q(conversation__isnull=True)
        | Q(conversation__in=BaseService.filter_visible(Conversation, user)),
        Q(message__isnull=True)
        | Q(message__in=BaseService.filter_visible(ChatMessage, user)),
        corpus=corpus,
        corpus_action__in=visible_actions,
    )
    for action in visible_actions:
        # Determine action type - use 'is not None' to handle CharField PKs
        if action.fieldset_id is not None:
            action_type = "fieldset"
        elif action.analyzer_id is not None:
            action_type = "analyzer"
        else:
            action_type = "agent"

        actions.append(
            {
                "id": str(action.id),
                "name": action.name,
                "action_type": action_type,
                "trigger": action.trigger,
                "disabled": action.disabled,
                "fieldset_id": (
                    str(action.fieldset_id) if action.fieldset_id is not None else None
                ),
                "analyzer_id": (
                    str(action.analyzer_id) if action.analyzer_id is not None else None
                ),
                "agent_config_id": (
                    str(action.agent_config_id)
                    if action.agent_config_id is not None
                    else None
                ),
                "task_instructions": action.task_instructions or "",
                "pre_authorized_tools": action.pre_authorized_tools or [],
            }
        )

    # Export executions if requested
    executions = []
    if include_executions:
        qs = visible_executions

        if since:
            qs = qs.filter(queued_at__gte=since)

        qs = qs.select_related("corpus_action", "document").order_by("-queued_at")

        if execution_limit:
            qs = qs[:execution_limit]

        exec_records = list(qs)
        affected_objects = CorpusActionService.readable_affected_objects(
            user, exec_records
        )
        for exec_record in exec_records:
            executions.append(
                {
                    "id": str(exec_record.id),
                    "action_name": exec_record.corpus_action.name,
                    "action_type": exec_record.action_type,
                    "document_id": str(exec_record.document_id),
                    "status": exec_record.status,
                    "trigger": exec_record.trigger,
                    "queued_at": (
                        exec_record.queued_at.isoformat()
                        if exec_record.queued_at
                        else None
                    ),
                    "started_at": (
                        exec_record.started_at.isoformat()
                        if exec_record.started_at
                        else None
                    ),
                    "completed_at": (
                        exec_record.completed_at.isoformat()
                        if exec_record.completed_at
                        else None
                    ),
                    "duration_seconds": exec_record.duration_seconds,
                    "affected_objects": affected_objects[exec_record.pk],
                    "error_message": exec_record.error_message or "",
                    "execution_metadata": exec_record.execution_metadata or {},
                }
            )

    # Calculate stats
    stats = visible_executions.aggregate(
        total=Count("id"),
        completed=Count("id", filter=Q(status="completed")),
        failed=Count("id", filter=Q(status="failed")),
    )

    return {
        "actions": actions,
        "executions": executions,
        "stats": {
            "total_executions": stats["total"] or 0,
            "completed": stats["completed"] or 0,
            "failed": stats["failed"] or 0,
            "exported_count": len(executions),
        },
    }

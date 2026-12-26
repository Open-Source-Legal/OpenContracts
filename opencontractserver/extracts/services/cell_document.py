"""Adapt one Datacell's authorized document to Tabula Razer."""

import json
import logging
from collections.abc import Iterator
from dataclasses import dataclass

from asgiref.sync import sync_to_async
from django.core.exceptions import PermissionDenied

from oc_extract.engine import DocumentContext
from oc_extract.index import DocumentIndex
from oc_extract.layout import LayoutIndex
from oc_extract.models import Annotation as IndexedAnnotation
from oc_extract.models import Document as IndexedDocument
from oc_extract.models import DocumentRelationship as IndexedDocumentRelationship
from oc_extract.models import Relationship as IndexedRelationship
from oc_extract.sources.base import SourceError
from opencontractserver.annotations.models import SPAN_LABEL, TOKEN_LABEL, Relationship
from opencontractserver.annotations.services.annotation_service import AnnotationService
from opencontractserver.annotations.services.relationship_service import (
    RelationshipService,
)
from opencontractserver.constants.annotations import OC_SUBTREE_GROUP_LABEL_NAME
from opencontractserver.constants.document_processing import (
    DOCX_MIME_TYPE,
    PDF_FILE_TYPES,
    TEXT_MIMETYPES,
)
from opencontractserver.constants.extraction import CELL_INDEX_ANNOTATION_BATCH_SIZE
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import DocumentPath
from opencontractserver.documents.services.relationships import (
    DocumentRelationshipService,
)
from opencontractserver.extracts.models import Datacell
from opencontractserver.llms.vector_stores.core_vector_stores import (
    CoreAnnotationVectorStore,
    VectorSearchQuery,
)
from opencontractserver.pipeline.utils import get_default_embedder_path
from opencontractserver.shared.services.base import BaseService
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.files import read_document_plain_text

logger = logging.getLogger(__name__)


def authorized_corpus(cell: Datacell) -> Corpus | None:
    """Resolve the extract's scope before opening storage or loading annotations."""
    user = cell.creator
    if BaseService.require_permission(cell.document, user, PermissionTypes.READ):
        raise PermissionDenied("Document is unavailable for extraction.")

    # A surviving (not soft-deleted) path in a corpus the creator can read.
    # Superseded rows count, so cells over older document versions still run;
    # a soft delete leaves the pre-delete row in place for the same reason.
    paths = DocumentPath.objects.filter(
        document_id=cell.document_id,
        is_deleted=False,
        corpus__in=BaseService.filter_visible(Corpus, user),
    )
    corpus_id = cell.extract.corpus_id if cell.extract is not None else None
    if corpus_id is not None:
        paths = paths.filter(corpus_id=corpus_id)
    path = paths.select_related("corpus").order_by("-is_current", "pk").first()
    if path is not None:
        return path.corpus
    if corpus_id is None:
        # Corpus-less extracts inherit a readable corpus of the document when
        # it has one. Otherwise the readable document runs standalone
        # (structural annotations only, nothing persisted), exactly like one
        # that never joined a corpus, so the outcome reveals no hidden corpus.
        return None
    raise PermissionDenied("Document is unavailable in the extraction corpus.")


def visible_annotations(cell: Datacell, corpus: Corpus | None):
    """Annotations a cell may read and cite.

    Excludes grounding spans that earlier extraction runs persisted
    (``is_grounding_source``): they echo another column's answer, not the
    document's own structure or labels.
    """
    return AnnotationService.get_document_annotations(
        cell.document_id,
        cell.creator,
        corpus.pk if corpus else None,
        check_current_version=False,
    ).exclude(is_grounding_source=True)


def _indexed_annotations(
    cell: Datacell, corpus: Corpus | None
) -> Iterator[IndexedAnnotation]:
    # ``json`` is each annotation's native position (PDF token references or
    # a character span); the index turns it into exact character segments.
    rows = (
        visible_annotations(cell, corpus)
        .order_by("pk")
        .values(
            "pk",
            "raw_text",
            "page",
            "structural",
            "parent_id",
            "annotation_type",
            "annotation_label__text",
            "annotation_label__label_type",
            "long_description",
            "json",
        )
    )
    for row in rows.iterator(chunk_size=CELL_INDEX_ANNOTATION_BATCH_SIZE):
        yield IndexedAnnotation(
            id=str(row["pk"]),
            raw_text=row["raw_text"] or "",
            page=row["page"],
            label=row["annotation_label__text"],
            label_type=row["annotation_label__label_type"],
            structural=row["structural"],
            parent_id=str(row["parent_id"]) if row["parent_id"] else None,
            annotation_type=row["annotation_type"],
            long_description=row["long_description"],
            # The column is untyped JSON; the index reads only objects.
            annotation_json=row["json"] if isinstance(row["json"], dict) else None,
        )


def _indexed_relationships(
    cell: Datacell, corpus: Corpus | None
) -> list[IndexedRelationship]:
    """The document's annotation relationships, with endpoints the cell can read.

    ``OC_SUBTREE_GROUP`` rows are left out, as the GraphQL source does: the
    server derives them from the parent links and ``OC_PARENT_CHILD`` rows
    the index already reads.
    """
    rows = list(
        RelationshipService.get_document_relationships(
            cell.document_id, cell.creator, corpus.pk if corpus else None
        )
        .exclude(relationship_label__text=OC_SUBTREE_GROUP_LABEL_NAME)
        .prefetch_related(None)
        .values_list("pk", "relationship_label__text", "structural")
    )
    endpoints: dict[int, tuple[list[str], list[str]]] = {
        pk: ([], []) for pk, _, _ in rows
    }
    visible = visible_annotations(cell, corpus).values("pk")
    for side, field in enumerate(("source_annotations", "target_annotations")):
        links = Relationship.objects.filter(
            pk__in=endpoints, **{f"{field}__in": visible}
        ).values_list("pk", field)
        for relationship_id, annotation_id in links.order_by("pk", field):
            endpoints[relationship_id][side].append(str(annotation_id))
    return [
        IndexedRelationship(
            id=str(pk),
            label=label,
            source_annotation_ids=tuple(endpoints[pk][0]),
            target_annotation_ids=tuple(endpoints[pk][1]),
            structural=structural,
        )
        for pk, label, structural in rows
    ]


def _indexed_document_relationships(
    cell: Datacell, corpus: Corpus | None
) -> list[IndexedDocumentRelationship]:
    """Links between this document and others the cell's creator can read."""
    document = cell.document
    rows = DocumentRelationshipService.get_relationships_for_document(
        cell.creator,
        document.pk,
        corpus.pk if corpus else None,
        include_historical=not document.is_current,
    ).values(
        "pk",
        "relationship_type",
        "annotation_label__text",
        "source_document_id",
        "source_document__title",
        "target_document_id",
        "target_document__title",
        "data",
    )
    return [
        IndexedDocumentRelationship(
            id=str(row["pk"]),
            relationship_type=row["relationship_type"],
            label=row["annotation_label__text"],
            source_document_id=str(row["source_document_id"]),
            target_document_id=str(row["target_document_id"]),
            source_document_title=row["source_document__title"],
            target_document_title=row["target_document__title"],
            data=row["data"],
        )
        for row in rows.order_by("pk")
    ]


@dataclass
class CellDocument:
    context: DocumentContext
    corpus: Corpus | None
    annotation_type: str | None
    #: Set when semantic search was refused mid-run. The engine reports any
    #: tool exception as an ordinary ``exception`` failure, so the task checks
    #: this to settle the cell as a permission failure instead.
    denied: str | None = None


def load_cell_document(cell: Datacell) -> CellDocument:
    corpus = authorized_corpus(cell)
    document = cell.document
    file_type = (document.file_type or "").lower()
    layout = None
    annotation_type = None
    text = ""
    if file_type in PDF_FILE_TYPES and document.pawls_parse_file:
        try:
            with document.pawls_parse_file.open("r") as f:
                layout = LayoutIndex.from_pawls(json.load(f))
            if layout is not None:
                # A PDF's text is its token layer's, so offsets and tokens agree.
                text, annotation_type = layout.text, TOKEN_LABEL
        except Exception:
            logger.warning(
                "Cannot load PDF coordinates for cell %s", cell.pk, exc_info=True
            )
    if not text:
        layout = annotation_type = None
        try:
            text = read_document_plain_text(document)
        except Exception:
            logger.warning(
                "Cannot load document text for cell %s", cell.pk, exc_info=True
            )
        if file_type in TEXT_MIMETYPES or file_type == DOCX_MIME_TYPE:
            annotation_type = SPAN_LABEL
    if not text:
        logger.warning(
            "Document text is empty for cell %s; using visible annotations", cell.pk
        )

    spec = IndexedDocument(
        id=str(document.pk),
        title=document.title,
        file_type=file_type,
        page_count=document.page_count,
    )
    index = DocumentIndex(
        spec,
        _indexed_annotations(cell, corpus),
        text,
        layout=layout,
        relationships=_indexed_relationships(cell, corpus),
        document_relationships=_indexed_document_relationships(cell, corpus),
    )

    @sync_to_async
    def search(query: str, limit: int) -> list[tuple[str, float]]:
        # Construct lazily: a short document can be answered without an embedder.
        try:
            store = CoreAnnotationVectorStore(
                user_id=cell.creator_id,
                document_id=document.pk,
                corpus_id=corpus.pk if corpus else None,
                embedder_path=None if corpus else get_default_embedder_path(),
                only_current_versions=False,
            )
            hits = store.hybrid_search(
                VectorSearchQuery(query_text=query, similarity_top_k=limit)
            )
            return [(str(hit.annotation.pk), hit.similarity_score) for hit in hits]
        except (PermissionDenied, PermissionError) as exc:
            # ``cell_document`` is bound below, before any search can run.
            cell_document.denied = str(exc) or "Document search was refused."
            raise PermissionError(cell_document.denied) from exc
        except Exception as exc:
            raise SourceError("Document search is unavailable") from exc

    cell_document = CellDocument(
        DocumentContext(spec, index, search), corpus, annotation_type
    )
    return cell_document

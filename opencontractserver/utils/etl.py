import base64
import io
import json
import logging
import os
import traceback
from typing import Any, cast

from django.contrib.auth import get_user_model
from django.core.files.storage import default_storage
from pydantic import TypeAdapter, ValidationError

from oc_extract.output_types import parse_output_type
from opencontractserver.annotations.compact_json import (
    compact_annotation_json,
    is_span_format,
    iter_page_annotations,
)
from opencontractserver.annotations.models import (
    DOC_TYPE_LABEL,
    RELATIONSHIP_LABEL,
    SPAN_LABEL,
    TOKEN_LABEL,
    Annotation,
    AnnotationLabel,
    Relationship,
)
from opencontractserver.annotations.services.annotation_service import AnnotationService
from opencontractserver.annotations.services.label_service import LabelService
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.enrichment.services import CorpusReferenceService
from opencontractserver.shared.services.authorization.annotations import corpus_rows
from opencontractserver.shared.services.authorization.corpuses import (
    documents_in_corpus,
)
from opencontractserver.shared.services.base import BaseService
from opencontractserver.types.dicts import (
    AnnotationLabelPythonType,
    BoundingBoxPythonType,
    LabelLookupPythonType,
    OpenContractDocExport,
    OpenContractsAnnotationPythonType,
    PawlsPagePythonType,
)
from opencontractserver.types.enums import AnnotationFilterMode, LabelType
from opencontractserver.utils.compact_pawls import expand_pawls_pages

logger = logging.getLogger(__name__)

#: The server's name for the column output-type parser, which is shared with
#: the standalone extraction package (``oc_extract.output_types``).
parse_model_or_primitive = parse_output_type
logger.setLevel(logging.DEBUG)

User = get_user_model()


def build_label_lookups(
    corpus_id: int,
    analysis_ids: list[int] | None = None,
    annotation_filter_mode: (
        AnnotationFilterMode | str
    ) = AnnotationFilterMode.CORPUS_LABELSET_ONLY,
    *,
    user,
) -> LabelLookupPythonType:
    """
    Build a label lookup dictionary for the specified corpus. Optionally filter
    out labels to only those found in certain analyses or combine with corpus label set.

    Args:
        corpus_id (int): The primary key of the corpus.
        analysis_ids (list[int] | None): Optional list of Analysis PKs.
        annotation_filter_mode (AnnotationFilterMode | str): An
            ``AnnotationFilterMode`` member or its equivalent string value
            (the two compare equal). One of:
          - "CORPUS_LABELSET_ONLY"
          - "CORPUS_LABELSET_PLUS_ANALYSES"
          - "ANALYSES_ONLY"

    Returns:
        LabelLookupPythonType: A dictionary with two keys:
            "text_labels": A dict of all token/text labels keyed by label PK.
            "doc_labels": A dict of all doc-type labels keyed by label PK.
    """
    logger.info(f"build_label_lookups for corpus id #{corpus_id}")

    # Normalize the boundary input to an enum member. The GraphQL/Celery
    # callers deliver a plain string; coercing here gives an invalid mode a
    # clear ValueError instead of a silent fallback to CORPUS_LABELSET_ONLY,
    # and lets every comparison below stay enum-to-enum.
    annotation_filter_mode = AnnotationFilterMode(annotation_filter_mode)

    found: set[int | None] = set()
    for model, label in (
        (Annotation, "annotation_label_id"),
        (Relationship, "relationship_label_id"),
    ):
        own = AnnotationService.export_rows(
            model, user, corpus_id, analysis_ids, annotation_filter_mode
        )
        # Every mode exports the parser output of the documents, and an import
        # skips a row whose label is missing from the archive.
        parsed = corpus_rows(model, user, corpus_id).filter(
            structural_set__isnull=False
        )
        for rows in (own, parsed):
            found.update(rows.values_list(label, flat=True).distinct())

    # Include every label that lives in the corpus's own LabelSet, even
    # if no annotation/relationship currently references it.  Required for
    # roundtrip-safety (fork ≡ export+import): an empty annotation under
    # a defined label is still a label the importer needs to recreate so
    # the forked corpus's labelset matches the source's.  Only kicks in
    # for the default and "labelset+analyses" modes; "analyses_only" keeps
    # its narrower contract.
    if annotation_filter_mode in (
        AnnotationFilterMode.CORPUS_LABELSET_ONLY,
        AnnotationFilterMode.CORPUS_LABELSET_PLUS_ANALYSES,
    ):
        try:
            corpus = BaseService.get_or_none(Corpus, corpus_id, user)
            if corpus is not None and corpus.label_set is not None:
                found.update(
                    LabelService.offered_labels(user, corpus).values_list(
                        "pk", flat=True
                    )
                )
        except Exception as e:
            logger.warning(
                "Could not augment label lookup with labelset labels for "
                "corpus %s: %s",
                corpus_id,
                e,
            )

    all_label_ids = {label_id for label_id in found if label_id is not None}
    logger.info(f"Found {len(all_label_ids)} labels in corpus label set")

    # Pull the corresponding AnnotationLabel objects
    labels = AnnotationLabel.objects.filter(pk__in=all_label_ids)

    text_labels: dict[str, AnnotationLabelPythonType] = {}
    doc_labels: dict[str, AnnotationLabelPythonType] = {}

    # Export all label types: TOKEN_LABEL, SPAN_LABEL, and RELATIONSHIP_LABEL
    # go into text_labels; DOC_TYPE_LABEL goes into doc_labels.
    # Each entry preserves its actual label_type for correct reconstruction on import.
    text_label_queryset = labels.filter(
        label_type__in=[TOKEN_LABEL, SPAN_LABEL, RELATIONSHIP_LABEL]
    )
    doc_type_labels_queryset = labels.filter(label_type=DOC_TYPE_LABEL)

    for tl in text_label_queryset:
        text_labels[str(tl.pk)] = {
            "id": str(tl.pk),
            "color": tl.color,
            "description": tl.description,
            "icon": tl.icon,
            "text": tl.text,
            "label_type": LabelType(tl.label_type),
        }

    for dl in doc_type_labels_queryset:
        doc_labels[str(dl.pk)] = {
            "id": str(dl.pk),
            "color": dl.color,
            "description": dl.description,
            "icon": dl.icon,
            "text": dl.text,
            "label_type": LabelType.DOC_TYPE_LABEL,
        }

    return {
        "text_labels": text_labels,
        "doc_labels": doc_labels,
    }


def build_document_export(
    label_lookups: LabelLookupPythonType,
    doc_id: int,
    corpus_id: int,
    analysis_ids: list[int] | None = None,
    annotation_filter_mode: (
        AnnotationFilterMode | str
    ) = AnnotationFilterMode.CORPUS_LABELSET_ONLY,
    *,
    user,
) -> tuple[
    str,
    str,
    OpenContractDocExport | None,
    dict[str, AnnotationLabelPythonType],
    dict[str, AnnotationLabelPythonType],
]:
    """
    Build an export for a given corpus on a given doc. For PDF files, this will burn in annotations
    by adding highlights and labels to the PDF. For non-PDF files, this will still export the
    annotation data in JSON format but skip the PDF processing.

    Additional args:
        analysis_ids: Optional list of analysis PKs to include in annotation selection
        annotation_filter_mode: How to filter annotations - "CORPUS_LABELSET_ONLY" (default),
            "CORPUS_LABELSET_PLUS_ANALYSES", or "ANALYSES_ONLY"

    Returns a 5-tuple ``(doc_name, base64_encoded_file, doc_annotation_json,
    text_labels, doc_labels)``. On failure, ``doc_name`` and
    ``base64_encoded_file`` are empty strings and ``doc_annotation_json`` is
    ``None`` — consumers should treat an empty ``doc_name`` OR a ``None``
    ``doc_annotation_json`` as a signal to skip that document.
    """

    logger.info(f"burn_doc_annotations - label_lookups: {label_lookups}")

    # Normalize the boundary input to an enum member before the broad
    # try/except below. The GraphQL/Celery callers deliver a plain string;
    # coercing here surfaces an invalid mode as a clear ValueError to the
    # caller instead of being swallowed into a silent empty-export tuple, and
    # lets every comparison below stay enum-to-enum.
    annotation_filter_mode = AnnotationFilterMode(annotation_filter_mode)

    try:

        text_labels = label_lookups["text_labels"]
        doc_labels = label_lookups["doc_labels"]

        doc = documents_in_corpus(Document.objects.all(), user, corpus_id).get(
            pk=doc_id
        )
        # Synthesize a stable, doc-unique filename when the document has
        # no file on disk.  Real production docs always have files, but
        # in-memory test fixtures sometimes don't — we still want them
        # to round-trip through V2 export/import (fork relies on this).
        # The filename must be unique per doc so it doesn't collide
        # inside the ZIP / annotated_docs dict.
        if doc.pdf_file and doc.pdf_file.name:
            doc_name = os.path.basename(doc.pdf_file.name)
        else:
            doc_name = f"document_{doc_id}.placeholder"

        # Check if document is a PDF
        is_pdf = doc.file_type == "application/pdf"
        logger.info(f"Document {doc_id} file_type: {doc.file_type}, is_pdf: {is_pdf}")

        extracted_document_content_json = ""
        try:
            txt_extract_name = doc.txt_extract_file.name
            if txt_extract_name:
                with default_storage.open(txt_extract_name) as content_file:
                    extracted_document_content_json = content_file.read().decode(
                        "utf-8"
                    )
        except Exception as e:
            logger.warning(f"Could not export doc text for doc {doc_id}: {e}")

        pawls_tokens: list[PawlsPagePythonType] = []
        try:
            pawls_parse_name = doc.pawls_parse_file.name
            if pawls_parse_name:
                with default_storage.open(pawls_parse_name) as pawls_file:
                    pawls_tokens = cast(
                        list[PawlsPagePythonType],
                        expand_pawls_pages(
                            json.loads(pawls_file.read().decode("utf-8"))
                        ),
                    )
        except Exception as e:
            logger.warning(f"Could not export pawls tokens for doc {doc_id}: {e}")

        annotated_pdf_bytes = io.BytesIO()
        doc_annotations = (
            AnnotationService.export_rows(
                Annotation, user, corpus_id, analysis_ids, annotation_filter_mode
            )
            .filter(document=doc)
            .select_related("annotation_label")
        )
        exported_ids = {row.pk for row in doc_annotations}
        links = CorpusReferenceService.open_links(doc_annotations, user)

        # Initialize document annotation JSON structure (used for both PDF and non-PDF)
        doc_annotation_json: OpenContractDocExport = {
            "doc_labels": [],
            "labelled_text": [],
            "title": doc.title or "",
            "description": doc.description,
            "custom_meta": doc.custom_meta,
            "content": extracted_document_content_json,
            "pawls_file_content": pawls_tokens,
            "page_count": doc.page_count,
            "file_type": doc.file_type,
            # Preserve the source-file hash so DocumentPath reconstruction
            # (which looks up corpus docs by hash) and document-level
            # conversation relinking (via ``chat_with_document_hash``) both
            # resolve correctly across roundtrips.
            "pdf_file_hash": doc.pdf_file_hash,
        }

        page_highlights: dict[str, dict[int, list[dict[str, int | float]]]] = {}
        page_sizes: dict[int, Any] = {}

        if pawls_tokens:
            # Tolerate slightly-malformed pawls payloads (older fixtures
            # sometimes use ``{"page": <int>, ...}`` instead of
            # ``{"page": {"index": N, ...}, ...}``).  page_sizes is only
            # used for the PDF-burn step, which has its own fallback,
            # so failure here is non-fatal.
            try:
                page_sizes = {
                    pawls_page["page"]["index"]: pawls_page["page"]
                    for pawls_page in pawls_tokens
                    if isinstance(pawls_page.get("page"), dict)
                }
            except Exception as e:
                logger.warning("Could not build page_sizes for doc %s: %s", doc_id, e)
                page_sizes = {}

        labelled_text = []
        labels_for_doc = []

        for annot in doc_annotations:
            if annot.annotation_label.label_type == DOC_TYPE_LABEL:
                labels_for_doc.append(f"{annot.annotation_label.text}")

            if annot.annotation_label.label_type in [TOKEN_LABEL, SPAN_LABEL]:
                annot_export = {
                    "id": f"{annot.id}",
                    "annotationLabel": f"{annot.annotation_label.id}",
                    "rawText": annot.raw_text,
                    "page": annot.page,
                    "annotation_json": (
                        compact_annotation_json(annot.json) if annot.json else {}
                    ),
                    # parent_id must use the same key type as ``id`` above
                    # (which is always a string), otherwise the import-side
                    # ``old_id_to_new_pk`` lookup misses on the second pass
                    # and the parent link is silently dropped.
                    "parent_id": (
                        str(annot.parent_id)
                        if annot.parent_id in exported_ids
                        else None
                    ),
                    "annotation_type": annot.annotation_type,
                    "structural": annot.structural,
                }
                if annot.content_modalities:
                    annot_export["content_modalities"] = annot.content_modalities
                if annot.long_description is not None:
                    annot_export["long_description"] = annot.long_description
                if annot.pk in links:
                    annot_export["link_url"] = links[annot.pk]
                labelled_text.append(annot_export)

                # Span annotations ({start, end}) don't have page-keyed structure
                if is_span_format(annot.json):
                    continue

                for page in iter_page_annotations(
                    annot.json, raw_text=annot.raw_text or ""
                ):
                    page_key = str(page.page_index)
                    logger.info(f"Processing annotation {annot.id} on page {page_key}")
                    logger.info(f"Highlight bounds: {page.bounds}")

                    if page_key in page_highlights:
                        if annot.annotation_label.id in page_highlights[page_key]:
                            page_highlights[page_key][annot.annotation_label.id].append(
                                page.bounds
                            )
                        else:
                            page_highlights[page_key][annot.annotation_label.id] = [
                                page.bounds
                            ]
                    else:
                        page_highlights[page_key] = {
                            annot.annotation_label.id: [page.bounds]
                        }

        doc_annotation_json["doc_labels"] = labels_for_doc
        doc_annotation_json["labelled_text"] = cast(
            list[OpenContractsAnnotationPythonType], labelled_text
        )

        # PDF-specific processing: burn annotations into PDF
        base64_encoded_message = ""
        # No file on disk -> synthesize a placeholder byte so the
        # importer can still materialize the document row.  Real
        # production docs always have files; this fallback exists so
        # in-memory test fixtures with stub Documents still round-trip
        # through fork (which now wraps export+import).
        #
        # Non-PDF documents (e.g. ``Readme.CAML``) without a populated
        # ``pdf_file`` ALSO get the placeholder so the zip member
        # exists on the import side.  On a re-roundtrip a non-PDF doc
        # that was imported from a previous round will have ``pdf_file``
        # set to the round-N placeholder bytes; we read those bytes back
        # so the zip carries something the next import can open without
        # losing the doc.
        if not (doc.pdf_file and doc.pdf_file.name):
            base64_encoded_message = base64.b64encode(b"\x00").decode("utf-8")
        elif not is_pdf:
            try:
                with doc.pdf_file.open("rb") as raw:
                    raw_bytes = raw.read()
                base64_encoded_message = base64.b64encode(raw_bytes).decode("utf-8")
            except Exception as e:
                logger.warning(
                    "Could not read non-PDF pdf_file for doc %s: %s — "
                    "falling back to placeholder byte.",
                    doc_id,
                    e,
                )
                base64_encoded_message = base64.b64encode(b"\x00").decode("utf-8")
        if is_pdf and doc.pdf_file and doc.pdf_file.name:
            logger.info(f"Processing as PDF document: {doc_id}")

            from pypdf import PdfReader, PdfWriter

            from opencontractserver.utils.files import (
                add_highlight_to_new_page,
                convert_hex_to_rgb_tuple,
                createHighlight,
            )

            try:
                pdf_input = PdfReader(doc.pdf_file.open(mode="rb"))
                pdf_output = PdfWriter()

                total_page_count = len(pdf_input.pages)

                logger.debug("Page_highlights: %s", page_highlights)
                logger.debug("Page_sizes: %s", page_sizes)

                for i in range(0, total_page_count):
                    pdf_page = pdf_input.pages[i]
                    page_box = pdf_page.mediabox

                    page_height = page_box.upper_left[1]
                    page_width = page_box.lower_right[0]

                    if f"{i + 1}" in page_highlights:
                        data_height = page_sizes[i + 1]["height"]
                        data_width = page_sizes[i + 1]["width"]

                        # Guard against zero-dimension pages (corrupt PAWLs,
                        # placeholder pages). Skipping the page is safer than
                        # raising and killing the entire highlight export.
                        if not data_width or not data_height:
                            logger.warning(
                                "Skipping highlight page %d: page_sizes has "
                                "zero dimension (width=%r, height=%r).",
                                i + 1,
                                data_width,
                                data_height,
                            )
                            continue

                        y_scale = float(page_height) / float(data_height)
                        x_scale = float(page_width) / float(data_width)

                        for label_id in page_highlights[f"{i + 1}"]:

                            label = text_labels[f"{label_id}"]
                            red, green, blue = convert_hex_to_rgb_tuple(label["color"])
                            color = (red / 256, green / 256, blue / 256)

                            for rect in page_highlights[f"{i + 1}"][label_id]:
                                highlight = createHighlight(
                                    round(x_scale * rect["left"]),
                                    round(float(page_height) - y_scale * rect["top"]),
                                    round(x_scale * rect["right"]),
                                    round(
                                        float(page_height) - y_scale * rect["bottom"]
                                    ),
                                    {"author": "Label:", "contents": label["text"]},
                                    color=color,
                                )

                                add_highlight_to_new_page(
                                    highlight, pdf_page, pdf_output
                                )

                    pdf_output.add_page(pdf_page)

                pdf_output.write(annotated_pdf_bytes)
                base64_encoded_data = base64.b64encode(annotated_pdf_bytes.getvalue())
                base64_encoded_message = base64_encoded_data.decode("utf-8")

            except Exception as e:
                logger.error(f"Could not process PDF due to error: {e}")
                logger.error(f"Stack trace: {traceback.format_exc()}")
                # Fall back to the raw PDF bytes so the import side still
                # has a file to materialize.  Annotation geometry is still
                # carried in ``doc_annotation_json``; only the visual
                # burned-in highlights are missing.  Without this fallback
                # a PDF that can't be parsed for highlighting (no PAWLS,
                # unusual layout, etc.) silently drops out of the ZIP and
                # the importer fails with "no item named ... in archive".
                try:
                    with doc.pdf_file.open("rb") as raw:
                        raw_bytes = raw.read()
                    base64_encoded_message = base64.b64encode(raw_bytes).decode("utf-8")
                except Exception as fallback_err:
                    logger.error(
                        "Raw-PDF fallback also failed for doc %s: %s",
                        doc_id,
                        fallback_err,
                    )
        else:
            logger.info(
                f"Skipping PDF processing for non-PDF document: {doc_id} (file_type: {doc.file_type})"
            )

        return (
            doc_name,
            base64_encoded_message,
            doc_annotation_json,
            text_labels,
            doc_labels,
        )

    except Exception as e:
        logger.error(f"Error building annotated doc for {doc_id}: {e}")
        logger.error(f"Stack trace: {traceback.format_exc()}")
        return "", "", None, {}, {}


def is_dict_instance_of_typed_dict(instance: dict, typed_dict: Any) -> bool:
    # validate with pydantic
    try:
        TypeAdapter(typed_dict).validate_python(instance)
        return True

    except ValidationError:
        return False


def pawls_bbox_to_funsd_box(
    pawls_bbox: BoundingBoxPythonType,
) -> tuple[float, float, float, float]:
    return (
        pawls_bbox["left"],
        pawls_bbox["top"],
        pawls_bbox["right"],
        pawls_bbox["bottom"],
    )

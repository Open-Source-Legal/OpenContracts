"""Char-span → PAWLs-token projection, shared across annotation producers.

PDF documents are token-indexed (PAWLs bounding boxes); char-offset spans are
indexed against the PAWLs-derived document text — the parser saves
``txt_extract_file`` from ``build_translation_layer(...).doc_text``
(``opencontractserver/pipeline/base/parser.py``), so offsets into that text
project onto token bounding boxes losslessly via PlasmaPDF.

This module is the single home for that projection. Consumers:

* the reference-enrichment writer (``opencontractserver/enrichment/writer.py``)
* annotation version review (``annotations/services/version_review.py``)

Datacell grounding instead persists the token locations Tabula Razer
computes (``opencontractserver/utils/extraction_grounding.py``).
"""

from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

from opencontractserver.utils.files import read_field_file_text


def load_document_text_and_layer(document: Any) -> tuple[str, Any, str]:
    """Load document text and the optional PlasmaPDF translation layer.

    Returns ``(doc_text, pdf_layer_or_none, annotation_type_const)`` —
    ``TOKEN_LABEL`` with a layer for PDFs, ``SPAN_LABEL`` with ``None`` for
    text/DOCX. Raises ``ValueError`` for unsupported types or missing files;
    callers that prefer a span fallback over failure catch it.
    """
    from opencontractserver.annotations.models import SPAN_LABEL, TOKEN_LABEL
    from opencontractserver.constants.document_processing import (
        DOCX_MIME_TYPE,
        PDF_FILE_TYPES,
        TEXT_MIMETYPES,
    )
    from opencontractserver.utils.compact_pawls import expand_pawls_pages

    file_type = (document.file_type or "").lower()

    if file_type in PDF_FILE_TYPES:
        if not document.pawls_parse_file:
            raise ValueError(
                f"PDF document id={document.id} lacks a PAWLS layer; "
                "cannot project spans onto tokens."
            )
        from plasmapdf.models.PdfDataLayer import build_translation_layer

        with document.pawls_parse_file.open("r") as f:
            pawls_tokens = expand_pawls_pages(json.load(f))

        pdf_layer = build_translation_layer(pawls_tokens)
        return pdf_layer.doc_text, pdf_layer, TOKEN_LABEL

    elif file_type in TEXT_MIMETYPES or file_type == DOCX_MIME_TYPE:
        if not document.txt_extract_file:
            raise ValueError(
                f"Document id={document.id} (type={file_type}) lacks "
                "txt_extract_file; cannot anchor spans."
            )
        doc_text = read_field_file_text(document.txt_extract_file)

        return doc_text, None, SPAN_LABEL

    else:
        raise ValueError(
            f"Unsupported file_type {file_type!r} for span anchoring on "
            f"document id={document.id}"
        )


def fold_lookalikes(text: str) -> str:
    """Fold OCR look-alikes the way PlasmaPDF folds a PDF text layer.

    ``’`` and ``´`` become ``'``; ``⋅`` becomes ``.``
    (``plasmapdf.models.PdfDataLayer.EQUIVALENT_CHARS``). Whether a stored
    text has these folded depends on the PlasmaPDF release that built it.
    0.1.1–0.1.3 did not fold ``’``, so ``txt_extract_file``s ingested from
    January 2025 until the 0.2.0 bump keep it, while a layer built now folds
    it. Parser annotations and LLM output never fold it.

    Every fold maps one character to one character, so offsets found in the
    folded text are valid in the original. Fold BOTH sides of any comparison
    or search between layer text and text from another source, then slice
    the unfolded original at the positions found.
    """
    from plasmapdf.models.PdfDataLayer import consolidate_common_equivalent_chars

    return consolidate_common_equivalent_chars(text)


def build_translation_layer_from_copy(pawls_pages: list) -> Any:
    """``build_translation_layer`` that leaves ``pawls_pages`` untouched.

    PlasmaPDF writes the look-alike fold (:func:`fold_lookalikes`) back into
    each token's ``text`` and keeps references to those token dicts. Use this
    instead whenever the caller keeps using the pages after building the
    layer (hands them to an analyzer, uploads or stores them), so they keep
    the parser's characters. Only token dicts are written, so pages and
    tokens are shallow-copied.
    """
    from plasmapdf.models.PdfDataLayer import build_translation_layer

    return build_translation_layer(
        [
            {**page, "tokens": [dict(token) for token in page["tokens"]]}
            for page in pawls_pages
        ]
    )


def span_annotation_payload(start: int, end: int, text: str) -> tuple[dict, int]:
    """Canonical ``(annotation_json, page)`` for a ``SPAN_LABEL`` annotation.

    The json shape (``{start, end, text}``) and the no-page sentinel are the
    contract the TXT renderer and the import anchorer
    (``annotation_anchoring._anchor_text``) share — build span payloads here
    so the shape cannot drift between producers.
    """
    from opencontractserver.constants.annotations import SPAN_NO_PAGE

    return {"start": start, "end": end, "text": text}, SPAN_NO_PAGE


def project_span_to_token_annotation(
    pdf_layer: Any,
    *,
    start: int,
    end: int,
    text: str,
    label_text: str,
) -> tuple[dict, int, str]:
    """Project a char-offset span onto PAWLs token bounding boxes.

    Returns ``(annotation_json, page, raw_text)`` ready for a ``TOKEN_LABEL``
    ``Annotation`` — ``raw_text`` is PlasmaPDF's token-joined rendering of the
    span (the canonical raw text for token annotations). Raises ``ValueError``
    when PlasmaPDF cannot determine the page — skipping (or falling back to a
    span) is preferred over saving with a wrong page, which produces a
    structurally incorrect annotation that confuses users clicking through to
    the source.
    """
    from plasmapdf.models.types import SpanAnnotation, TextSpan

    span = TextSpan(id=str(uuid4()), start=start, end=end, text=text)
    oc_ann = pdf_layer.create_opencontract_annotation_from_span(
        SpanAnnotation(span=span, annotation_label=label_text)
    )
    page = oc_ann.get("page")
    if page is None:
        raise ValueError(
            f"PlasmaPDF could not determine page for span [{start}:{end}]."
        )
    return oc_ann["annotation_json"], page, oc_ann["rawText"]

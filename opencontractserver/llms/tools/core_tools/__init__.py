"""Framework-agnostic core tool functions for document and note operations.

This package preserves the public surface of the original
``opencontractserver.llms.tools.core_tools`` module — every name that used to
live in the single-file module is still importable from this path.  The
implementation has been split into category-specific submodules
(``notes``, ``descriptions``, ``annotations`` etc.) to keep individual files at
a reviewable size; the re-exports below ensure no consumer needs to update
import paths.
"""

import logging

# Re-export model classes that historically lived at the module level.  Tests
# patch attributes such as ``opencontractserver.llms.tools.core_tools.Document``
# directly, so these names must remain accessible on the package namespace.
from opencontractserver.annotations.models import Note, NoteRevision  # noqa: F401
from opencontractserver.corpuses.models import Corpus  # noqa: F401
from opencontractserver.documents.models import Document  # noqa: F401

from ._helpers import (  # noqa: F401
    _apply_ndiff_patch,
    _db_sync_to_async,
    _token_count,
)
from .annotations import (  # noqa: F401
    AnnotationItem,
    aadd_annotations_from_exact_strings,
    add_annotations_from_exact_strings,
    aduplicate_annotations_with_label,
    duplicate_annotations_with_label,
)
from .caml_article import (  # noqa: F401
    CAML_ARTICLE_TITLE,
    aapply_caml_article_edit,
    apropose_caml_citation_match,
    aread_corpus_caml_article,
)
from .corpus_branding import aregenerate_corpus_icon  # noqa: F401
from .corpus_references import (  # noqa: F401
    aapply_corpus_reference_enrichment,
    abootstrap_authority_corpus,
    acrawl_authorities,
    adiscover_authorities,
    alist_wanted_authorities,
    apply_corpus_reference_enrichment,
    ascan_corpus_references,
    bootstrap_authority_corpus,
    crawl_authorities,
    discover_authorities,
    list_wanted_authorities,
    scan_corpus_references,
)
from .descriptions import (  # noqa: F401
    aget_corpus_description,
    aget_document_description,
    aupdate_corpus_description,
    aupdate_corpus_description_as_version,
    aupdate_document_description,
    get_corpus_description,
    get_document_description,
    update_corpus_description,
    update_document_description,
)
from .document_indexing import (  # noqa: F401
    IndexEntryItem,
    acreate_document_index,
    create_document_index,
)
from .document_summaries import (  # noqa: F401
    aget_document_summary,
    aget_document_summary_at_version,
    aget_document_summary_diff,
    aget_document_summary_versions,
    aupdate_document_summary,
    get_document_summary,
    get_document_summary_at_version,
    get_document_summary_diff,
    get_document_summary_versions,
    update_document_summary,
)
from .documents import (  # noqa: F401
    adelete_document,
    amove_document,
    arename_document,
    asearch_corpus_documents,
    delete_document,
    move_document,
    rename_document,
    search_corpus_documents,
)
from .extracts_and_analyzers import (  # noqa: F401
    alist_analyzers,
    alist_fieldsets,
    alist_recent_analyses,
    alist_recent_extracts,
    astart_analysis,
    astart_extract,
    list_analyzers,
    list_fieldsets,
    list_recent_analyses,
    list_recent_extracts,
    start_analysis,
    start_extract,
)
from .graph_navigation import (  # noqa: F401
    afind_documents_citing,
    aget_document_references,
    aget_reference_neighborhood,
    aread_reference_target,
    find_documents_citing,
    get_document_references,
    get_reference_neighborhood,
    read_reference_target,
)
from .links import acreate_markdown_link, create_markdown_link  # noqa: F401
from .md_summaries import (  # noqa: F401
    aget_md_summary_token_length,
    aload_document_md_summary,
    get_md_summary_token_length,
    load_document_md_summary,
)
from .memory import aget_corpus_memory, asuggest_memory_update  # noqa: F401
from .multi_corpus import asearch_across_corpora  # noqa: F401
from .notes import (  # noqa: F401
    aadd_document_note,
    add_document_note,
    aget_note_content_token_length,
    aget_notes_for_document_corpus,
    aget_partial_note_content,
    asearch_document_notes,
    aupdate_document_note,
    aupdate_document_note_as_version,
    get_note_content_token_length,
    get_notes_for_document_corpus,
    get_partial_note_content,
    search_document_notes,
    update_document_note,
)
from .page_images import aget_page_image, get_page_image  # noqa: F401
from .pii import (  # noqa: F401
    ENTITY_GROUP_LABELS,
    ascan_and_annotate_pii,
)
from .search import (  # noqa: F401
    asearch_exact_text_as_sources,
    search_exact_text_as_sources,
)
from .text_document_import import (  # noqa: F401
    acreate_or_update_text_document,
    aupload_text_document,
    create_or_update_text_document,
    upload_text_document,
)
from .text_extracts import (  # noqa: F401
    aload_document_txt_extract,
    get_cached_txt_extract_length,
    is_txt_extract_cached,
    load_document_txt_extract,
)

logger = logging.getLogger(__name__)

__all__ = [
    # Helpers (kept private but historically importable from this module)
    "_apply_ndiff_patch",
    "_db_sync_to_async",
    "_token_count",
    # Re-exported model classes (test patch targets)
    "Corpus",
    "Document",
    "Note",
    "NoteRevision",
    # md_summary file helpers
    "aget_md_summary_token_length",
    "aload_document_md_summary",
    "get_md_summary_token_length",
    "load_document_md_summary",
    # Notes
    "aadd_document_note",
    "add_document_note",
    "aget_note_content_token_length",
    "aget_notes_for_document_corpus",
    "aget_partial_note_content",
    "asearch_document_notes",
    "aupdate_document_note",
    "aupdate_document_note_as_version",
    "get_note_content_token_length",
    "get_notes_for_document_corpus",
    "get_partial_note_content",
    "search_document_notes",
    "update_document_note",
    # Plain-text extracts
    "aload_document_txt_extract",
    "get_cached_txt_extract_length",
    "is_txt_extract_cached",
    "load_document_txt_extract",
    # Descriptions
    "aget_corpus_description",
    "aget_document_description",
    "aupdate_corpus_description",
    "aupdate_corpus_description_as_version",
    "aupdate_document_description",
    "get_corpus_description",
    "get_document_description",
    "update_corpus_description",
    "update_document_description",
    # Document summary versioning
    "aget_document_summary",
    "aget_document_summary_at_version",
    "aget_document_summary_diff",
    "aget_document_summary_versions",
    "aupdate_document_summary",
    "get_document_summary",
    "get_document_summary_at_version",
    "get_document_summary_diff",
    "get_document_summary_versions",
    "update_document_summary",
    # Annotations
    "AnnotationItem",
    "aadd_annotations_from_exact_strings",
    "add_annotations_from_exact_strings",
    "ascan_corpus_references",
    "scan_corpus_references",
    "aapply_corpus_reference_enrichment",
    "apply_corpus_reference_enrichment",
    "alist_wanted_authorities",
    "list_wanted_authorities",
    "abootstrap_authority_corpus",
    "adiscover_authorities",
    "acrawl_authorities",
    "bootstrap_authority_corpus",
    "discover_authorities",
    "crawl_authorities",
    "aduplicate_annotations_with_label",
    "duplicate_annotations_with_label",
    # CAML article review (Readme.CAML)
    "CAML_ARTICLE_TITLE",
    "aapply_caml_article_edit",
    "apropose_caml_citation_match",
    "aread_corpus_caml_article",
    # Corpus icon (logo) regeneration
    "aregenerate_corpus_icon",
    # Document indexing
    "IndexEntryItem",
    "acreate_document_index",
    "create_document_index",
    # Search
    "asearch_across_corpora",
    "asearch_exact_text_as_sources",
    "search_exact_text_as_sources",
    # Graph traversal (walk the materialised reference graph)
    "afind_documents_citing",
    "aget_document_references",
    "aget_reference_neighborhood",
    "aread_reference_target",
    "find_documents_citing",
    "get_document_references",
    "get_reference_neighborhood",
    "read_reference_target",
    # Page images
    "aget_page_image",
    "get_page_image",
    # Markdown links
    "acreate_markdown_link",
    "create_markdown_link",
    # Document / corpus file management (search / move / rename / delete)
    "adelete_document",
    "amove_document",
    "arename_document",
    "asearch_corpus_documents",
    "delete_document",
    "move_document",
    "rename_document",
    "search_corpus_documents",
    # Text document create / version-up
    "acreate_or_update_text_document",
    "aupload_text_document",
    "create_or_update_text_document",
    "upload_text_document",
    # Extracts & analyzers
    "alist_analyzers",
    "alist_fieldsets",
    "alist_recent_analyses",
    "alist_recent_extracts",
    "astart_analysis",
    "astart_extract",
    "list_analyzers",
    "list_fieldsets",
    "list_recent_analyses",
    "list_recent_extracts",
    "start_analysis",
    "start_extract",
    # Corpus memory
    "aget_corpus_memory",
    "asuggest_memory_update",
    # PII scanning and annotation
    "ENTITY_GROUP_LABELS",
    "ascan_and_annotate_pii",
]

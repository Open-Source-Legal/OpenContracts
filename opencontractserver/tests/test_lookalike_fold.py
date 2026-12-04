"""Look-alike folding across PlasmaPDF releases (issue #2611).

PlasmaPDF folds OCR look-alikes such as ``’`` into the PDF text layer, but
0.1.1–0.1.3 lost ``’`` from the set. A layer built now (0.2.0) folds it, while
``txt_extract_file``s ingested under those releases, parser annotations and LLM
output keep it. Every comparison between those sources folds both sides with
``opencontractserver.utils.span_projection.fold_lookalikes``.
"""

import json
import os
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import SimpleTestCase, TestCase
from plasmapdf.models.PdfDataLayer import build_translation_layer
from pypdf import PdfWriter

from opencontractserver.annotations.models import SPAN_LABEL, TOKEN_LABEL, Annotation
from opencontractserver.annotations.services.version_review import (
    AnnotationVersionReviewService,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.enrichment import constants as C
from opencontractserver.enrichment.extractor import Candidate
from opencontractserver.enrichment.resolver import ReferenceResolver, SectionAnno
from opencontractserver.enrichment.services import EnrichmentService
from opencontractserver.llms.tools.core_tools.annotations import (
    add_annotations_from_exact_strings,
)
from opencontractserver.llms.tools.core_tools.document_indexing import (
    create_document_index,
)
from opencontractserver.llms.tools.core_tools.search import (
    search_exact_text_as_sources,
)
from opencontractserver.pipeline.base.file_types import FileTypeEnum
from opencontractserver.tests.test_extraction_grounding import _build_pawls_for_text
from opencontractserver.utils.span_projection import (
    build_translation_layer_from_copy,
    fold_lookalikes,
)
from scripts.remote_ingest.parsers import DOCLING, LocalParsers

User = get_user_model()

# As plasmapdf 0.1.1–0.1.3, parsers and LLMs write it.
UNFOLDED = "Directors’ Duties"
# As a plasmapdf 0.2.0 layer writes it.
FOLDED = "Directors' Duties"


class FoldLookalikesTests(SimpleTestCase):
    def test_folds_right_single_quote(self):
        self.assertEqual(fold_lookalikes(UNFOLDED), FOLDED)

    def test_keeps_length(self):
        text = "a’b´c⋅d‘e"
        self.assertEqual(len(fold_lookalikes(text)), len(text))

    def test_matches_the_layer_fold(self):
        text = f"See {UNFOLDED} here."
        layer = build_translation_layer(json.loads(_build_pawls_for_text([text])))
        self.assertEqual(layer.doc_text, fold_lookalikes(text))


class TranslationLayerFromCopyTests(SimpleTestCase):
    def test_folds_the_layer_and_leaves_the_pages(self):
        pages = json.loads(_build_pawls_for_text([UNFOLDED]))
        stored = deepcopy(pages)

        layer = build_translation_layer_from_copy(pages)

        self.assertEqual(layer.doc_text, FOLDED)
        self.assertEqual(pages, stored)


class RemoteIngestPawlsTests(SimpleTestCase):
    """Remote ingest uploads the exported PAWLS as the document's PAWLS."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config_path = Path(tmp.name) / "parsers.json"
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        db_settings = patch(
            "opencontractserver.documents.models.PipelineSettings.get_instance"
        )
        db_settings.start()
        self.addCleanup(db_settings.stop)

    def test_export_keeps_the_parser_characters(self):
        self.config_path.write_text(
            json.dumps(
                {
                    "parsers": {FileTypeEnum.PDF.mimetype: DOCLING},
                    "settings": {
                        DOCLING: {
                            "service_url": "http://parser/parse",
                            "extract_images": False,
                            "max_chord_tasks": 0,
                        }
                    },
                }
            )
        )
        router = LocalParsers(str(self.config_path))
        parser, method = router.parsers[FileTypeEnum.PDF.mimetype]
        pages = json.loads(_build_pawls_for_text([UNFOLDED]))
        export = {
            "content": UNFOLDED,
            "page_count": 1,
            "pawls_file_content": pages,
            "labelled_text": [],
            "relationships": [],
        }
        writer = PdfWriter()
        writer.add_blank_page(width=612, height=792)
        source = BytesIO()
        writer.write(source)

        with patch.object(parser, method, return_value=export):
            result = router.parse(source.getvalue(), filename="doc.pdf")

        self.assertEqual(result["content"], FOLDED)
        tokens = result["pawls_file_content"][0]["tokens"]
        self.assertEqual(" ".join(t["text"] for t in tokens), UNFOLDED)


class SectionResolverFoldTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="fold-resolver", password="p")
        self.doc = Document.objects.create(title="Primary", creator=self.user)
        self.resolver = ReferenceResolver([self.doc])
        self.cand = Candidate(
            reference_type=C.REF_SECTION,
            start=0,
            end=5,
            raw_text=f'see "{FOLDED}"',
            normalized_data={"heading": FOLDED},
        )

    def test_folded_heading_matches_parser_section(self):
        sections = [SectionAnno(id=7, raw_text=UNFOLDED)]
        r = self.resolver.resolve_section(
            self.cand, self.doc.id, doc_text="...", sections=sections
        )
        self.assertEqual(r.resolution_status, C.STATUS_RESOLVED)
        self.assertEqual(r.target_annotation_id, 7)

    def test_heading_text_fallback_crosses_the_fold(self):
        text = f"intro... {UNFOLDED}\nThe board owes..."
        r = self.resolver.resolve_section(
            self.cand, self.doc.id, doc_text=text, sections=[]
        )
        self.assertEqual(r.resolution_status, C.STATUS_RESOLVED)
        self.assertEqual(r.target_offset, text.find(UNFOLDED))


class VersionReviewProposeFoldTests(SimpleTestCase):
    """A raw text stored under 0.1.x still places on a version whose layer folds it."""

    def test_token_annotation_places_on_folded_layer(self):
        layer = build_translation_layer(
            json.loads(_build_pawls_for_text([f"The {UNFOLDED} clause."]))
        )
        annotation = Annotation(raw_text=UNFOLDED, annotation_type=TOKEN_LABEL)
        proposal = AnnotationVersionReviewService.propose(
            annotation, None, loaded=(layer.doc_text, layer, TOKEN_LABEL)
        )
        self.assertIsNotNone(proposal)
        self.assertEqual(proposal["raw_text"], FOLDED)
        self.assertEqual(proposal["page"], 0)

    def test_span_annotation_takes_text_from_the_new_version(self):
        text = f"The {FOLDED} clause."
        annotation = Annotation(raw_text=UNFOLDED, annotation_type=SPAN_LABEL)
        proposal = AnnotationVersionReviewService.propose(
            annotation, None, loaded=(text, None, SPAN_LABEL)
        )
        self.assertIsNotNone(proposal)
        self.assertEqual(proposal["raw_text"], FOLDED)
        start = text.find(FOLDED)
        self.assertEqual(
            proposal["json"],
            {"start": start, "end": start + len(FOLDED), "text": FOLDED},
        )


class PdfExactTextToolFoldTests(TestCase):
    """Agent tools find a quote with ``’`` in a layer that folded it."""

    PAGES = [f"The board owes {UNFOLDED} to the company.", "Second page."]

    def setUp(self):
        self.user = User.objects.create_user(username="fold-tools", password="p")
        self.corpus = Corpus.objects.create(title="Fold corpus", creator=self.user)
        pdf_doc = Document.objects.create(
            title="Fold PDF", creator=self.user, file_type="application/pdf"
        )
        pdf_doc.pawls_parse_file.save(
            "fold.pawls",
            ContentFile(_build_pawls_for_text(self.PAGES).encode("utf-8")),
        )
        self.doc, _, _ = self.corpus.add_document(document=pdf_doc, user=self.user)

    def test_search_exact_text(self):
        sources = search_exact_text_as_sources(self.doc.id, [UNFOLDED])
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0].content, FOLDED)
        self.assertEqual(sources[0].metadata["page"], 0)

    def test_add_annotations_from_exact_strings(self):
        ids = add_annotations_from_exact_strings(
            [{"label_text": "Duty", "exact_string": UNFOLDED}],
            document_id=self.doc.id,
            corpus_id=self.corpus.id,
            creator_id=self.user.id,
        )
        self.assertEqual(len(ids), 1)
        self.assertEqual(Annotation.objects.get(pk=ids[0]).raw_text, FOLDED)

    def test_create_document_index(self):
        ids = create_document_index(
            [{"title": "Duties", "exact_string": UNFOLDED, "parent_index": -1}],
            document_id=self.doc.id,
            corpus_id=self.corpus.id,
            creator_id=self.user.id,
        )
        self.assertEqual(len(ids), 1)
        self.assertEqual(Annotation.objects.get(pk=ids[0]).page, 0)


class EnrichmentMentionFoldTests(TestCase):
    """A txt extract ingested under 0.1.1–0.1.3 keeps ``’``; the layer folds it.

    The writer must still project the mention onto tokens instead of falling
    back to a span.
    """

    PAGES = [
        "We are subject to Section 203 of the Delaware General Corporation "
        f"Law. See “{UNFOLDED}” for board obligations.",
    ]

    def setUp(self):
        self.user = User.objects.create_user(username="fold-enrich", password="p")
        self.corpus = Corpus.objects.create(title="Fold PDF", creator=self.user)
        pawls_json = _build_pawls_for_text(self.PAGES)
        layer = build_translation_layer(json.loads(pawls_json))
        self.assertIn(FOLDED, layer.doc_text)

        pdf_doc = Document.objects.create(
            title="Fold primary", creator=self.user, file_type="application/pdf"
        )
        pdf_doc.pawls_parse_file.save(
            "doc.pawls", ContentFile(pawls_json.encode("utf-8"))
        )
        legacy_txt = layer.doc_text.replace(FOLDED, UNFOLDED)
        pdf_doc.txt_extract_file.save(
            "doc.txt", ContentFile(legacy_txt.encode("utf-8"))
        )
        self.doc, _, _ = self.corpus.add_document(document=pdf_doc, user=self.user)

    def test_mention_with_unfolded_quote_projects_onto_tokens(self):
        EnrichmentService().apply(corpus_id=self.corpus.id, creator_id=self.user.id)

        mentions = list(
            Annotation.objects.filter(
                document=self.doc,
                corpus=self.corpus,
                annotation_label__text=C.LABEL_REF_SECTION,
                raw_text__contains="Duties",
            )
        )
        self.assertTrue(mentions, "expected the see-quoted section mention")
        for mention in mentions:
            self.assertEqual(mention.annotation_type, TOKEN_LABEL, mention.raw_text)
            self.assertNotIn("start", mention.json)

"""PDF layers and relationships reach a cell's Tabula Razer index (issue #2609)."""

import json

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import SimpleTestCase, TestCase
from plasmapdf.models.PdfDataLayer import build_translation_layer
from pydantic_ai.messages import ModelResponse, ToolCallPart

from oc_extract.index import DocumentIndex
from oc_extract.layout import LayoutIndex
from oc_extract.models import Document as IndexedDocument
from opencontractserver.annotations.compact_json import expand_annotation_json
from opencontractserver.annotations.models import (
    RELATIONSHIP_LABEL,
    TOKEN_LABEL,
    Annotation,
    AnnotationLabel,
    Relationship,
    StructuralAnnotationSet,
)
from opencontractserver.constants.annotations import (
    OC_PARENT_CHILD_LABEL_NAME,
    OC_SUBTREE_GROUP_LABEL_NAME,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentRelationship
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.extracts.services.cell_document import load_cell_document
from opencontractserver.tasks.data_extract_tasks import doc_extract_query_task
from opencontractserver.tests.cell_model import cell_answer, cell_model
from opencontractserver.tests.fixtures import SAMPLE_PAWLS_FILE_ONE_PATH
from opencontractserver.tests.test_extraction_grounding import _build_pawls_for_text
from opencontractserver.utils.compact_pawls import compact_pawls_pages
from opencontractserver.utils.span_projection import (
    fold_lookalikes,
    project_span_to_token_annotation,
)

BOILERPLATE = "Governing law is Delaware."
WORDS = len(BOILERPLATE.split())


def _tokens_on(page: int) -> dict:
    """v1 token ``annotation_json`` for the whole boilerplate on ``page``."""
    return {
        str(page): {
            "bounds": {"top": 0, "bottom": 0, "left": 0, "right": 0},
            "tokensJsons": [{"pageIndex": page, "tokenIndex": i} for i in range(WORDS)],
            "rawText": BOILERPLATE,
        }
    }


class CellDocumentNativeLayerTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="layers")
        self.corpus = Corpus.objects.create(title="Layers", creator=self.user)
        original = Document.objects.create(
            title="Agreement", creator=self.user, file_type="application/pdf"
        )
        self.document, _, _ = self.corpus.add_document(
            document=original, user=self.user
        )
        # Stored as ``FileTypeEnum.PDF`` rather than the MIME type.
        self.document.file_type = "pdf"
        pawls = _build_pawls_for_text([BOILERPLATE, BOILERPLATE])
        self.document.pawls_parse_file.save("a.pawls", ContentFile(pawls.encode()))
        fieldset = Fieldset.objects.create(name="Law", creator=self.user)
        column = Column.objects.create(
            name="Law",
            query="Governing law",
            output_type="str",
            fieldset=fieldset,
            creator=self.user,
        )
        extract = Extract.objects.create(
            corpus=self.corpus, fieldset=fieldset, creator=self.user
        )
        self.cell = Datacell.objects.create(
            extract=extract, column=column, document=self.document, creator=self.user
        )
        self.clause = AnnotationLabel.objects.create(
            text="Clause", creator=self.user, label_type=TOKEN_LABEL
        )

    def annotate(self, page: int, document=None) -> Annotation:
        return Annotation.objects.create(
            document=document or self.document,
            corpus=self.corpus,
            raw_text=BOILERPLATE,
            page=page,
            annotation_label=self.clause,
            annotation_type=TOKEN_LABEL,
            creator=self.user,
            json=_tokens_on(page),
        )

    def relate(self, label_text: str, sources, targets) -> Relationship:
        label, _ = AnnotationLabel.objects.get_or_create(
            text=label_text, creator=self.user, label_type=RELATIONSHIP_LABEL
        )
        relationship = Relationship.objects.create(
            relationship_label=label,
            document=self.document,
            corpus=self.corpus,
            creator=self.user,
        )
        relationship.source_annotations.set(sources)
        relationship.target_annotations.set(targets)
        return relationship

    def test_token_annotation_places_on_its_own_occurrence(self):
        second = self.annotate(page=1)

        source = load_cell_document(self.cell)

        index = source.context.index
        self.assertEqual(source.annotation_type, TOKEN_LABEL)
        self.assertIsNotNone(index.layout)
        start = len(BOILERPLATE) + 1
        self.assertEqual(index.span(str(second.pk)), (start, start + len(BOILERPLATE)))

    def test_pdf_stored_as_pdf_grounds_to_native_tokens(self):
        with cell_answer(lambda prompt: BOILERPLATE):
            doc_extract_query_task.si(self.cell.pk).apply().get()

        self.cell.refresh_from_db()
        self.assertIsNone(self.cell.failed, self.cell.stacktrace)
        grounded = self.cell.sources.get(is_grounding_source=True)
        self.assertEqual(grounded.annotation_type, TOKEN_LABEL)
        self.assertEqual(grounded.page, 0)
        self.assertEqual(grounded.raw_text, BOILERPLATE)
        self.assertEqual(
            expand_annotation_json(grounded.json)["0"]["tokensJsons"],
            _tokens_on(0)["0"]["tokensJsons"],
        )

    def test_relationships_shape_hierarchy_and_hide_unreadable_endpoints(self):
        parent, child = self.annotate(page=0), self.annotate(page=1)
        other, _, _ = self.corpus.add_document(
            document=Document.objects.create(title="Other", creator=self.user),
            user=self.user,
        )
        elsewhere = self.annotate(page=0, document=other)
        hierarchy = self.relate(OC_PARENT_CHILD_LABEL_NAME, [parent], [child])
        link = self.relate("Refers to", [child], [parent, elsewhere])
        self.relate(OC_SUBTREE_GROUP_LABEL_NAME, [parent], [child])

        index = load_cell_document(self.cell).context.index

        self.assertEqual(index.parent(str(child.pk)), index.get(str(parent.pk)))
        relationships = {r.id: r for r in index.relationships}
        self.assertEqual(set(relationships), {str(hierarchy.pk), str(link.pk)})
        self.assertEqual(
            relationships[str(link.pk)].target_annotation_ids, (str(parent.pk),)
        )

    def test_structural_set_hierarchy_reaches_corpus_and_standalone_cells(self):
        structural_set = StructuralAnnotationSet.objects.create(
            content_hash="layers", creator=self.user
        )
        parent, child = (
            Annotation.objects.create(
                structural_set=structural_set,
                structural=True,
                raw_text=BOILERPLATE,
                page=page,
                annotation_label=self.clause,
                annotation_type=TOKEN_LABEL,
                creator=self.user,
                json=_tokens_on(page),
            )
            for page in (0, 1)
        )
        label, _ = AnnotationLabel.objects.get_or_create(
            text=OC_PARENT_CHILD_LABEL_NAME,
            creator=self.user,
            label_type=RELATIONSHIP_LABEL,
        )
        hierarchy = Relationship.objects.create(
            structural_set=structural_set,
            structural=True,
            relationship_label=label,
            creator=self.user,
        )
        hierarchy.source_annotations.set([parent])
        hierarchy.target_annotations.set([child])
        self.document.structural_annotation_set = structural_set
        self.document.save(update_fields=["structural_annotation_set"])
        # The same parse, in no corpus: its cell runs standalone.
        standalone = Document.objects.create(
            title="Standalone",
            creator=self.user,
            file_type="pdf",
            pawls_parse_file=self.document.pawls_parse_file.name,
            structural_annotation_set=structural_set,
        )
        standalone_cell = Datacell.objects.create(
            extract=Extract.objects.create(
                fieldset=self.cell.column.fieldset, creator=self.user
            ),
            column=self.cell.column,
            document=standalone,
            creator=self.user,
        )

        for cell, corpus in ((self.cell, self.corpus), (standalone_cell, None)):
            with self.subTest(corpus=corpus):
                source = load_cell_document(cell)
                index = source.context.index
                self.assertEqual(source.corpus, corpus)
                self.assertEqual(index.parent(str(child.pk)), index.get(str(parent.pk)))

    def test_document_relationships_keep_their_data(self):
        other, _, _ = self.corpus.add_document(
            document=Document.objects.create(title="Amendment", creator=self.user),
            user=self.user,
        )
        link = DocumentRelationship.objects.create(
            source_document=other,
            target_document=self.document,
            relationship_type="RELATIONSHIP",
            annotation_label=AnnotationLabel.objects.create(
                text="Amends", creator=self.user, label_type=RELATIONSHIP_LABEL
            ),
            corpus=self.corpus,
            data={"effective": "2026-01-01"},
            creator=self.user,
        )

        index = load_cell_document(self.cell).context.index

        [indexed] = index.document_relationships
        self.assertEqual(indexed.id, str(link.pk))
        self.assertEqual(indexed.source_document_id, str(other.pk))
        self.assertEqual(indexed.source_document_title, "Amendment")
        self.assertEqual(indexed.label, "Amends")
        self.assertEqual(indexed.data, {"effective": "2026-01-01"})

        tools: list[str] = []

        def respond(messages, info):
            tools.extend(tool.name for tool in info.function_tools)
            return ModelResponse(
                parts=[ToolCallPart(info.output_tools[0].name, {"response": None})]
            )

        with cell_model(respond):
            doc_extract_query_task.si(self.cell.pk).apply().get()
        self.assertIn("get_document_relationships", tools)


class StoredPawlsLayerTests(SimpleTestCase):
    """On a real parse, stored compact, the cell's layer agrees with PlasmaPDF.

    Grounding rows key on ``raw_text`` (a slice of the cell's text) and store
    token locations, so both must match what PlasmaPDF produced before. The
    cell's layer keeps ``’`` as plasmapdf 0.1.1–0.1.3 did, which keeps those
    keys unchanged; 0.2.0 folds it (#2611). The fold maps one character to
    one, so the texts agree through ``fold_lookalikes`` and every token
    location still agrees.
    """

    def test_text_and_token_locations_match_plasmapdf(self):
        pages = json.loads(SAMPLE_PAWLS_FILE_ONE_PATH.read_text())
        layout = LayoutIndex.from_pawls(compact_pawls_pages(pages))
        assert layout is not None
        plasma = build_translation_layer(pages)
        self.assertNotEqual(layout.text, plasma.doc_text)  # the sample has ’
        self.assertEqual(fold_lookalikes(layout.text), plasma.doc_text)

        index = DocumentIndex(
            IndexedDocument(id="1", file_type="pdf"), [], layout.text, layout=layout
        )
        text = index.text
        for start in range(0, len(text) - 80, len(text) // 25):
            end = start + 80
            native = index.native_location(start, end)
            assert native is not None
            json_, page, _ = project_span_to_token_annotation(
                plasma, start=start, end=end, text=text[start:end], label_text="x"
            )
            with self.subTest(start=start):
                self.assertEqual(native.page, page)
                self.assertEqual(
                    {
                        key: v["tokensJsons"]
                        for key, v in native.annotation_json.items()
                    },
                    {str(key): v["tokensJsons"] for key, v in json_.items()},
                )

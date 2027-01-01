"""Parser output is shared by every copy of a document, in any corpus.

The tests store a parse the way ``BaseParser`` does, then look at it through the
fork, export, import and GraphQL code that users reach.
"""

from importlib import import_module
from unittest.mock import patch

from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from opencontractserver.annotations.models import (
    Annotation,
    AnnotationLabel,
    Relationship,
    StructuralAnnotationSet,
)
from opencontractserver.annotations.services import (
    AnnotationService,
    RelationshipService,
)
from opencontractserver.constants.annotations import OC_SUBTREE_GROUP_LABEL_NAME
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import (
    CorpusService,
    DocumentLifecycleService,
)
from opencontractserver.documents.models import Document
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.pipeline.base.parser import BaseParser
from opencontractserver.pipeline.utils import get_default_embedder_path
from opencontractserver.shared.services.authorization.labels import label_reaches_beyond
from opencontractserver.tasks.export_tasks_v2 import build_corpus_v2_zip
from opencontractserver.tasks.import_tasks_v2 import import_corpus_v2_from_bytes
from opencontractserver.tests._corpus_fixture import _MINIMAL_PDF_BYTES
from opencontractserver.tests.helpers import execute_as
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.utils.corpus_forking import build_fork_corpus_task
from opencontractserver.utils.embedding_identity import search_identity
from opencontractserver.utils.export_v2 import package_structural_annotation_set
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)

MIGRATION = "opencontractserver.annotations.migrations.0110_parser_output_has_no_corpus"
PASSAGES = ["1. Term", "The term is one year.", "It renews."]


class StubParser(BaseParser):
    title = "Stub"

    def _parse_document_impl(self, user_id, doc_id, **kwargs):
        raise NotImplementedError


def parsed_file(passages=PASSAGES):
    """A heading with paragraphs below it, as a parser returns them."""
    return {
        "title": "Lease",
        "description": "",
        "content": "\n".join(passages),
        "page_count": 1,
        "pawls_file_content": [
            {"page": {"width": 612, "height": 792, "index": 0}, "tokens": []}
        ],
        "doc_labels": [],
        "labelled_text": [
            {
                "id": str(number),
                "annotationLabel": "Paragraph" if number else "Heading",
                "rawText": text,
                "page": 0,
                "annotation_json": {},
                "parent_id": "0" if number else None,
                "annotation_type": "TOKEN_LABEL",
                "structural": True,
            }
            for number, text in enumerate(passages)
        ],
        "relationships": [
            {
                "id": "contains",
                "relationshipLabel": "Contains",
                "source_annotation_ids": ["0"],
                "target_annotation_ids": [str(n) for n in range(1, len(passages))],
                "structural": True,
            }
        ],
    }


class SharedParserOutputTestCase(TestCase):
    def setUp(self):
        for task in (
            "calculate_embeddings_for_annotation_batch",
            "calculate_embeddings_for_relationship_batch",
        ):
            patcher = patch(f"opencontractserver.tasks.embeddings_task.{task}.delay")
            patcher.start()
            self.addCleanup(patcher.stop)
        self.owner = self.user("owner")
        self.corpus = Corpus.objects.create(title="Leases", creator=self.owner)
        self.document = self.upload(self.corpus)

    def user(self, name):
        return get_user_model().objects.create_user(username=name, password="x")

    def upload(self, corpus, user=None, passages=PASSAGES, file_hash="a" * 64):
        """Upload a file into ``corpus`` and store its parse."""
        user = user or self.owner
        document, _, _ = corpus.import_content(
            content=_MINIMAL_PDF_BYTES,
            user=user,
            path=f"/lease-{Document.objects.count()}.pdf",
            title="Lease",
        )
        Document.objects.filter(pk=document.pk).update(
            pdf_file_hash=file_hash, backend_lock=False
        )
        StubParser().save_parsed_data(
            user.pk, document.pk, parsed_file(passages), corpus_id=corpus.pk
        )
        document.refresh_from_db()
        return document

    def fork(self, corpus=None, user=None):
        task = build_fork_corpus_task((corpus or self.corpus).pk, user or self.owner)
        return Corpus.objects.get(pk=task.apply().get())

    def document_in(self, corpus):
        return Document.objects.get(
            path_records__corpus=corpus,
            path_records__is_current=True,
            file_type="application/pdf",
        )

    def passages(self, corpus, document=None, user=None):
        """What the document view lists, in reading order."""
        document = document or self.document_in(corpus)
        rows = AnnotationService.get_document_annotations(
            document_id=document.pk, user=user or self.owner, corpus_id=corpus.pk
        )
        return [row.raw_text for row in rows.order_by("pk")]


class ForkTests(SharedParserOutputTestCase):
    def test_a_fork_shows_the_parsed_passages(self):
        fork = self.fork()

        for corpus in (self.corpus, fork):
            with self.subTest(corpus=corpus.title):
                self.assertEqual(self.passages(corpus), PASSAGES)
                rows = AnnotationService.get_corpus_annotations(corpus.pk, self.owner)
                self.assertEqual(rows.count(), len(PASSAGES))
        self.assertEqual(
            self.document_in(fork).structural_annotation_set_id,
            self.document.structural_annotation_set_id,
        )

    def test_a_fork_shows_how_the_passages_relate(self):
        fork = self.fork()
        groups = RelationshipService.get_document_relationships(
            document_id=self.document_in(fork).pk,
            user=self.owner,
            corpus_id=fork.pk,
            structural=True,
        )
        self.assertEqual(
            {group.relationship_label.text for group in groups},
            {"Contains", OC_SUBTREE_GROUP_LABEL_NAME},
        )

    def test_a_fork_outlives_its_source(self):
        fork = self.fork()
        rows = Relationship.objects.filter(
            structural_set=self.document.structural_annotation_set
        )
        self.assertEqual(rows.count(), 2)

        self.corpus.delete()

        self.assertEqual(self.passages(fork), PASSAGES)
        self.assertEqual(rows.count(), 2)

    def test_only_readers_of_the_fork_see_its_passages(self):
        fork = self.fork()
        reader, stranger = self.user("reader"), self.user("stranger")
        grant(reader, fork, [P.READ])

        self.assertEqual(self.passages(fork, user=reader), PASSAGES)
        self.assertEqual(self.passages(self.corpus, user=reader), [])
        self.assertEqual(self.passages(fork, user=stranger), [])
        self.assertFalse(
            AnnotationService.get_corpus_annotations(fork.pk, stranger).exists()
        )

    def test_the_archive_of_a_fork_is_complete(self):
        """Another user, who can see neither corpus, imports it from the archive."""
        archive = build_corpus_v2_zip(self.fork().pk, self.owner)
        other = self.user("other")
        target = Corpus.objects.create(title="Imported", creator=other)

        self.assertIsNotNone(import_corpus_v2_from_bytes(archive, other.pk, target.pk))

        self.assertEqual(self.passages(target, user=other), PASSAGES)
        self.assertNotEqual(
            self.document_in(target).structural_annotation_set_id,
            self.document.structural_annotation_set_id,
        )
        # A second generation must keep the labels as well.
        archive = build_corpus_v2_zip(target.pk, other)
        third = self.user("third")
        copy = Corpus.objects.create(title="Imported again", creator=third)
        self.assertIsNotNone(import_corpus_v2_from_bytes(archive, third.pk, copy.pk))
        self.assertEqual(self.passages(copy, user=third), PASSAGES)

    def test_an_archive_keeps_the_reading_order(self):
        """PostgreSQL returns a row that was changed after the others."""
        first = Annotation.objects.get(raw_text=PASSAGES[0])
        Annotation.objects.filter(pk=first.pk).update(is_public=True)

        shared = package_structural_annotation_set(
            self.document.structural_annotation_set, corpus_id=self.corpus.pk
        )

        assert shared is not None
        self.assertEqual(
            [row["rawText"] for row in shared["structural_annotations"]], PASSAGES
        )


class RepeatedUploadTests(SharedParserOutputTestCase):
    def test_each_upload_of_the_same_file_has_its_own_parse(self):
        other = Corpus.objects.create(title="Other", creator=self.owner)
        uploads = [
            (self.corpus, self.document),
            (self.corpus, self.upload(self.corpus)),
            (other, self.upload(other)),
        ]
        for corpus, document in uploads:
            self.assertEqual(self.passages(corpus, document), PASSAGES)
        sets = {document.structural_annotation_set_id for _, document in uploads}
        self.assertEqual(len(sets), len(uploads))

    def test_a_deleted_upload_leaves_the_others_alone(self):
        fork = self.fork()
        second = self.upload(self.corpus)
        first_set = self.document.structural_annotation_set

        DocumentLifecycleService.soft_delete_document(
            user=self.owner, document=self.document, corpus=self.corpus
        )
        deleted, error = DocumentLifecycleService.permanently_delete_document(
            user=self.owner, document=self.document, corpus=self.corpus
        )

        self.assertTrue(deleted, error)
        self.assertEqual(self.passages(self.corpus, second), PASSAGES)
        # The fork still shows the first parse, so it is not removed.
        self.assertEqual(self.passages(fork), PASSAGES)
        self.assertTrue(StructuralAnnotationSet.objects.filter(pk=first_set.pk))

    def test_a_set_without_a_parse_is_not_shared_with_another_upload(self):
        """An import can make a set that holds only the text of a file."""
        empty = StructuralAnnotationSet.objects.create(
            content_hash="b" * 64, creator=self.owner
        )
        scan = Document.objects.create(
            title="Scan", creator=self.owner, structural_annotation_set=empty
        )
        upload = self.upload(self.corpus, file_hash="b" * 64)

        self.assertNotEqual(upload.structural_annotation_set_id, empty.pk)
        self.assertEqual(self.passages(self.corpus, upload), PASSAGES)
        scan.refresh_from_db()
        self.assertEqual(scan.structural_annotation_set, empty)
        self.assertFalse(empty.structural_annotations.exists())


class JobTests(SharedParserOutputTestCase):
    def test_a_job_gets_each_annotation_on_the_current_documents_once(self):
        twin = Document.objects.create(
            title="Twin",
            creator=self.owner,
            structural_annotation_set=self.document.structural_annotation_set,
        )
        self.corpus.add_document(document=twin, user=self.owner)
        for document in (self.document, self.upload(self.corpus)):
            Annotation.objects.create(
                raw_text=f"On {document.pk}",
                document=document,
                corpus=self.corpus,
                creator=self.owner,
            )
        DocumentLifecycleService.soft_delete_document(
            user=self.owner, document=document, corpus=self.corpus
        )

        rows = CorpusService.annotations_in_corpus(self.corpus)
        self.assertCountEqual(
            rows.values_list("raw_text", flat=True),
            [*PASSAGES, f"On {self.document.pk}"],
        )


class ViewedCorpusTests(SharedParserOutputTestCase):
    """A shared passage links to the corpus and the document it is viewed in."""

    def setUp(self):
        super().setUp()
        self.forked = self.fork()

    def places(self, rows):
        return {(row["document"]["id"], row["corpus"]["id"]) for row in rows}

    def place(self, corpus):
        return (
            to_global_id("DocumentType", self.document_in(corpus).pk),
            to_global_id("CorpusType", corpus.pk),
        )

    def test_mention_search_finds_the_passage_in_each_corpus(self):
        query = """
            query ($text: String, $corpus: ID) {
                searchAnnotationsForMention(textSearch: $text, corpusId: $corpus) {
                    edges { node { rawText document { id } corpus { id } } }
                }
            }
        """
        reader = self.user("reader")
        for corpus in (self.corpus, self.forked):
            grant(reader, corpus, [P.READ])
            for user in (self.owner, reader):
                with self.subTest(corpus=corpus.title, user=user.username):
                    data = execute_as(
                        user,
                        query,
                        text="one year",
                        corpus=to_global_id("CorpusType", corpus.pk),
                    )["searchAnnotationsForMention"]["edges"]
                    self.assertEqual(
                        [edge["node"]["rawText"] for edge in data], [PASSAGES[1]]
                    )
                    self.assertEqual(
                        self.places(edge["node"] for edge in data),
                        {self.place(corpus)},
                    )

    def test_semantic_search_finds_the_passage_in_each_corpus(self):
        embedder = get_default_embedder_path()
        configuration, dimension = search_identity(embedder)
        assert dimension is not None
        vector = [1.0] * dimension
        Annotation.objects.get(raw_text=PASSAGES[1]).add_embedding(
            embedder, vector, configuration=configuration
        )
        query = """
            query ($corpus: ID) {
                semanticSearch(query: "How long?", corpusId: $corpus) {
                    document { id } corpus { id }
                    annotation { rawText document { id } corpus { id } }
                }
            }
        """
        for corpus in (self.corpus, self.forked):
            self.assertEqual(corpus.preferred_embedder, embedder)
            with self.subTest(corpus=corpus.title), patch(
                "opencontractserver.llms.vector_stores.base_vector_store"
                ".generate_embeddings_from_text",
                return_value=(embedder, vector),
            ):
                hits = execute_as(
                    self.owner, query, corpus=to_global_id("CorpusType", corpus.pk)
                )["semanticSearch"]
                self.assertEqual(
                    [hit["annotation"]["rawText"] for hit in hits], [PASSAGES[1]]
                )
                self.assertEqual(self.places(hits), {self.place(corpus)})
                self.assertEqual(
                    self.places(hit["annotation"] for hit in hits),
                    {self.place(corpus)},
                )

    def test_corpus_cards_link_into_the_corpus_on_screen(self):
        query = """
            query ($corpus: ID) {
                annotations(corpusId: $corpus, structural: true) {
                    edges { node { document { id } corpus { id } } }
                }
            }
        """
        for corpus in (self.corpus, self.forked):
            data = execute_as(
                self.owner, query, corpus=to_global_id("CorpusType", corpus.pk)
            )["annotations"]["edges"]
            self.assertEqual(len(data), len(PASSAGES))
            self.assertEqual(
                self.places(edge["node"] for edge in data), {self.place(corpus)}
            )

    def test_more_documents_take_no_more_queries(self):
        query = """
            query ($corpus: ID) {
                annotations(corpusId: $corpus, structural: true) {
                    edges { node { document { id title } corpus { id title } } }
                }
            }
        """
        corpus = to_global_id("CorpusType", self.corpus.pk)

        def queries(documents):
            with CaptureQueriesContext(connection) as captured:
                rows = execute_as(self.owner, query, corpus=corpus)
            edges = rows["annotations"]["edges"]
            self.assertEqual(len(edges), documents * len(PASSAGES))
            return len(captured)

        queries(1)  # warms the per-process caches
        one = queries(1)
        self.upload(self.corpus)
        self.upload(self.corpus)
        self.assertEqual(queries(3), one)

    def test_a_search_everywhere_names_a_document_with_its_own_corpus(self):
        rows = execute_as(
            self.owner,
            """query ($text: String!) {
                discoverAnnotations(textSearch: $text) {
                    rawText document { id } corpus { id }
                }
            }""",
            text="one year",
        )["discoverAnnotations"]
        self.assertEqual([row["rawText"] for row in rows], [PASSAGES[1]])
        self.assertLess(
            self.places(rows), {self.place(self.corpus), self.place(self.forked)}
        )

    def test_a_private_corpus_is_not_named(self):
        """READ on the document alone shows the passage, not where it is filed."""
        reader = self.user("reader")
        grant(reader, self.document, [P.READ])
        rows = execute_as(
            reader,
            """query { annotations(structural: true) {
                edges { node { document { id } corpus { id } } }
            } }""",
        )["annotations"]["edges"]
        self.assertEqual(len(rows), len(PASSAGES))
        for row in rows:
            self.assertEqual(row["node"]["document"]["id"], self.place(self.corpus)[0])
            self.assertIsNone(row["node"]["corpus"])

    def test_the_label_panel_counts_the_passages(self):
        query = """
            query ($corpus: ID!) {
                corpusIntelligenceAggregates(corpusId: $corpus) {
                    labelDistribution { label count }
                }
            }
        """
        for corpus in (self.corpus, self.forked):
            data = execute_as(
                self.owner, query, corpus=to_global_id("CorpusType", corpus.pk)
            )["corpusIntelligenceAggregates"]["labelDistribution"]
            self.assertEqual(
                {row["label"]: row["count"] for row in data},
                {"Paragraph": 2, "Heading": 1},
            )

    def test_an_extract_cell_opens_its_source(self):
        fieldset = Fieldset.objects.create(name="Terms", creator=self.owner)
        column = Column.objects.create(
            fieldset=fieldset, name="Term", output_type="str", creator=self.owner
        )
        extract = Extract.objects.create(
            name="Terms", corpus=self.forked, fieldset=fieldset, creator=self.owner
        )
        document = self.document_in(self.forked)
        extract.documents.add(document)
        cell = Datacell.objects.create(
            extract=extract,
            column=column,
            document=document,
            data_definition="str",
            creator=self.owner,
        )
        cell.sources.add(Annotation.objects.get(raw_text=PASSAGES[1]))
        cells = execute_as(
            self.owner,
            """query ($id: ID!) { extract(id: $id) { fullDatacellList {
                fullSourceList { document { id } corpus { id } }
            } } }""",
            id=to_global_id("ExtractType", extract.pk),
        )["extract"]["fullDatacellList"]
        self.assertEqual(
            self.places(cells[0]["fullSourceList"]), {self.place(self.forked)}
        )


class LabelTests(SharedParserOutputTestCase):
    """A label on parser output shows in every copy of the document."""

    def setUp(self):
        super().setUp()
        self.uploader = self.user("uploader")
        grant(self.uploader, self.corpus, [P.READ, P.CREATE, P.UPDATE])
        document = self.upload(self.corpus, user=self.uploader)
        self.label = AnnotationLabel.objects.create(text="Clause", creator=self.owner)
        Annotation.objects.filter(structural_set__documents=document).update(
            annotation_label=self.label
        )

    def reaches_beyond(self, action):
        return label_reaches_beyond(self.owner, self.label, action)

    def test_the_corpus_owner_may_rename_what_others_uploaded(self):
        self.assertFalse(self.reaches_beyond(P.UPDATE))
        self.assertTrue(self.reaches_beyond(P.DELETE))

    def test_a_copy_in_someone_elses_corpus_keeps_its_labels(self):
        self.fork()
        self.assertFalse(self.reaches_beyond(P.UPDATE))

        self.fork(user=self.uploader)
        self.assertTrue(self.reaches_beyond(P.UPDATE))


class SeparateParsesMigrationTests(SharedParserOutputTestCase):
    """Rows as releases before 0110 stored them, then the migration."""

    def setUp(self):
        super().setUp()
        self.other = Corpus.objects.create(title="Other", creator=self.owner)
        self.old_set = self.document.structural_annotation_set
        self.bind(self.old_set, self.corpus)

    def bind(self, struct_set, corpus):
        struct_set.structural_annotations.update(corpus=corpus)
        struct_set.structural_relationships.filter(
            relationship_label__text="Contains"
        ).update(corpus=corpus)

    def upload_into_old_set(self, corpus, **kwargs):
        """An upload whose rows joined the set that already existed."""
        document = self.upload(corpus or self.other, **kwargs)
        own = document.structural_annotation_set
        self.bind(own, corpus)
        for model in (Annotation, Relationship):
            model.objects.filter(structural_set=own).update(structural_set=self.old_set)
        Document.objects.filter(pk=document.pk).update(
            structural_annotation_set=self.old_set
        )
        own.delete()
        return document

    def migrate(self):
        module = import_module(MIGRATION)
        for step in (module.separate_parses, module.clear_corpus):
            step(apps, None)

    def test_forks_show_the_passages_afterwards(self):
        fork = self.fork()
        self.assertEqual(self.passages(fork), [])
        ids = set(self.old_set.structural_annotations.values_list("pk", flat=True))

        self.migrate()

        for corpus in (self.corpus, fork):
            self.assertEqual(self.passages(corpus), PASSAGES)
        self.document.refresh_from_db()
        self.assertEqual(self.document.structural_annotation_set, self.old_set)
        self.assertEqual(
            set(self.old_set.structural_annotations.values_list("pk", flat=True)), ids
        )

    def test_uploads_of_one_file_are_separated(self):
        second = self.upload_into_old_set(self.other)
        # What people did with the second parse has to stay attached to it.
        passage = Annotation.objects.get(corpus=self.other, raw_text=PASSAGES[1])
        fork, second_fork = self.fork(), self.fork(self.other)
        groups = Relationship.objects.filter(structural_set__isnull=False).count()

        self.migrate()
        self.migrate()  # after an interruption it runs again

        for corpus in (self.corpus, self.other, fork, second_fork):
            with self.subTest(corpus=corpus.title):
                self.assertEqual(self.passages(corpus), PASSAGES)
        second.refresh_from_db()
        self.document.refresh_from_db()
        self.assertEqual(self.document.structural_annotation_set, self.old_set)
        self.assertNotEqual(second.structural_annotation_set, self.old_set)
        self.assertEqual(
            second.structural_annotation_set.pawls_parse_file, second.pawls_parse_file
        )
        passage.refresh_from_db()
        self.assertEqual(passage.structural_set, second.structural_annotation_set)
        self.assertEqual(
            Relationship.objects.filter(structural_set__isnull=False).count(), groups
        )
        for group in Relationship.objects.filter(structural_set__isnull=False):
            joined = [*group.source_annotations.all(), *group.target_annotations.all()]
            self.assertEqual(
                {row.structural_set_id for row in joined}, {group.structural_set_id}
            )

    def test_a_parse_stored_without_a_corpus_keeps_its_set(self):
        """The first upload went into no corpus, the second into one."""
        self.bind(self.old_set, None)
        second = self.upload_into_old_set(self.other)
        self.assertEqual(len(self.passages(self.other, second)), 2 * len(PASSAGES))

        self.migrate()

        self.assertEqual(self.passages(self.other, second), PASSAGES)
        self.assertEqual(self.passages(self.corpus), PASSAGES)

    def test_a_document_keeps_rows_that_no_other_parse_repeats(self):
        """Rows added to the set by hand or by an older release are not lost."""
        self.bind(self.old_set, None)
        second = self.upload_into_old_set(self.other, passages=["1. Term"])

        self.migrate()

        self.assertEqual(
            sorted(self.passages(self.other, second)), sorted([*PASSAGES, "1. Term"])
        )

    def test_rows_on_a_document_keep_their_corpus(self):
        note = Annotation.objects.create(
            document=self.document,
            corpus=self.corpus,
            raw_text="Check this",
            annotation_label=AnnotationLabel.objects.create(
                text="Todo", creator=self.owner
            ),
            creator=self.owner,
        )
        self.migrate()
        note.refresh_from_db()
        self.assertEqual(note.corpus, self.corpus)

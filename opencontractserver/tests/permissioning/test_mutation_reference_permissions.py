"""Permission checks on destinations and references submitted to mutations."""

import json
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase, override_settings
from walls import barriers

from config.graphql.schema import schema
from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import (
    RELATIONSHIP_LABEL,
    TOKEN_LABEL,
    Annotation,
    AnnotationLabel,
    LabelSet,
    Relationship,
)
from opencontractserver.constants.permissioning import REFERENCE_NOT_FOUND
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import (
    Document,
    DocumentPath,
    DocumentRelationship,
)
from opencontractserver.extracts.models import Extract, Fieldset
from opencontractserver.extracts.services.metadata import MetadataService
from opencontractserver.tasks.export_tasks_v2 import build_corpus_v2_zip
from opencontractserver.tasks.extract_orchestrator_tasks import run_extract
from opencontractserver.tasks.import_tasks import import_document_to_corpus
from opencontractserver.tasks.lookup_tasks import build_label_lookups_task
from opencontractserver.tests.helpers import use_legacy_document_paths
from opencontractserver.types.enums import AnnotationFilterMode
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User, UserExport
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)


class MutationReferencePermissions(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="owner")
        self.editor = User.objects.create_user(username="editor")
        self.labels = LabelSet.objects.create(title="Shared", creator=self.owner)
        self.corpus = Corpus.objects.create(
            title="Corpus", label_set=self.labels, creator=self.owner
        )
        self.c = to_global_id("CorpusType", self.corpus.pk)
        self.doc = Document.objects.create(
            title="First", creator=self.editor, file_type="text/plain"
        )
        self.other = Document.objects.create(title="Second", creator=self.editor)
        for doc in (self.doc, self.other):
            DocumentPath.objects.create(
                corpus=self.corpus,
                creator=self.owner,
                document=doc,
                path=f"/{doc.title}",
                version_number=1,
            )
        self.extract = Extract.objects.create(
            name="Public",
            creator=self.owner,
            is_public=True,
            fieldset=Fieldset.objects.create(name="Fields", creator=self.owner),
        )

    def execute(self, mutation, **variables):
        result = schema.execute_sync(
            mutation,
            variable_values=variables,
            context_value=SimpleNamespace(user=self.editor),
        )
        self.assertIsNone(result.errors)
        return result.data

    def test_annotated_import_checks_before_enqueue_and_after_revocation(self):
        data = {
            "doc_data": {
                "title": "New",
                "content": "",
                "description": "",
                "doc_labels": [],
                "labelled_text": [],
                "page_count": 1,
                "pawls_file_content": [],
            },
            "pdf_name": "new",
            "pdf_base64": "",
            "text_labels": {},
            "doc_labels": {},
        }

        def submit():
            return self.execute(
                """mutation($corpus: String!, $data: String!) {
                    importAnnotatedDocToCorpus(targetCorpusId:$corpus, documentImportData:$data) { ok message }
                }""",
                corpus=self.c,
                data=json.dumps(data),
            )["importAnnotatedDocToCorpus"]

        with patch(
            "opencontractserver.document_imports.services.import_document_to_corpus.s"
        ) as queue:
            for permissions in ([], [P.READ, P.UPDATE], [P.READ, P.CREATE]):
                grant(self.editor, self.corpus, permissions)
                self.assertFalse(submit()["ok"])
            queue.assert_not_called()
            grant(self.editor, self.corpus, [P.READ, P.CREATE, P.UPDATE])
            result = submit()
            self.assertTrue(result["ok"], result)
            queue.assert_called_once_with(
                target_corpus_id=self.corpus.pk,
                user_id=self.editor.pk,
                document_import_data=data,
            )
            queued = queue.call_args.kwargs

        grant(self.editor, self.corpus, [P.READ])
        with patch(
            "opencontractserver.tasks.import_tasks.prepare_import_labels"
        ) as labels:
            self.assertIsNone(import_document_to_corpus.run(**queued))
            labels.assert_not_called()

    def test_only_readable_documents_are_added_to_a_corpus_one_can_edit(self):
        mine = Document.objects.create(title="Mine", creator=self.editor)
        hidden = Document.objects.create(title="Hidden", creator=self.owner)
        ids = [to_global_id("DocumentType", d.pk) for d in (mine, hidden)]

        def add():
            return self.execute(
                """mutation($corpus: String!, $documents: [String]!) {
                    linkDocumentsToCorpus(corpusId:$corpus, documentIds:$documents) { ok message }
                }""",
                corpus=self.c,
                documents=ids,
            )["linkDocumentsToCorpus"]

        def titles():
            paths = DocumentPath.objects.filter(corpus=self.corpus, is_deleted=False)
            return sorted(paths.values_list("document__title", flat=True))

        before = titles()
        for rights in ([], [P.READ]):
            grant(self.editor, self.corpus, rights)
            self.assertFalse(add()["ok"])
        self.assertEqual(titles(), before)

        grant(self.editor, self.corpus, [P.READ, P.UPDATE])
        self.assertEqual(
            add(), {"ok": True, "message": "Successfully added 1 document(s)"}
        )
        self.assertEqual(titles(), sorted([*before, "Mine"]))

    def test_import_cannot_extend_someone_elses_label_set(self):
        grant(self.editor, self.corpus, [P.READ, P.CREATE, P.UPDATE])
        with patch(
            "opencontractserver.tasks.import_tasks.prepare_import_labels"
        ) as labels:
            import_document_to_corpus.run(
                self.corpus.pk, self.editor.pk, {"text_labels": {"new": {}}}
            )
            labels.assert_not_called()

    def test_relationship_label_checked_on_create_update_and_move(self):
        grant(self.editor, self.corpus, [P.CRUD])
        label = AnnotationLabel.objects.create(
            creator=self.owner, text="Private", label_type=RELATIONSHIP_LABEL
        )
        gid = to_global_id("AnnotationLabelType", label.pk)

        def create():
            return self.execute(
                """mutation($c:String!, $d:String!, $t:String!, $l:String!) {
                    createDocumentRelationship(corpusId:$c, sourceDocumentId:$d, targetDocumentId:$t,
                        relationshipType:"RELATIONSHIP", annotationLabelId:$l) { ok message }
                }""",
                c=self.c,
                d=to_global_id("DocumentType", self.doc.pk),
                t=to_global_id("DocumentType", self.other.pk),
                l=gid,
            )["createDocumentRelationship"]

        self.assertFalse(create()["ok"])
        self.assertFalse(DocumentRelationship.objects.exists())
        self.labels.annotation_labels.add(label)
        result = create()
        self.assertTrue(result["ok"], result)
        rel = DocumentRelationship.objects.get(corpus=self.corpus)
        other_label = AnnotationLabel.objects.create(
            creator=self.owner, text="Unrelated", label_type=RELATIONSHIP_LABEL
        )
        use_legacy_document_paths()
        target = Corpus.objects.create(creator=self.editor, title="Target")
        for doc in (self.doc, self.other):
            DocumentPath.objects.create(
                corpus=target,
                document=doc,
                creator=self.editor,
                path=f"/{doc.title}",
                version_number=1,
            )
        for changes in (
            {"label": to_global_id("AnnotationLabelType", other_label.pk)},
            {"target": to_global_id("CorpusType", target.pk)},
        ):
            result = self.execute(
                """mutation($id:String!, $label:String, $target:String) {
                  updateDocumentRelationship(documentRelationshipId:$id,
                    annotationLabelId:$label, corpusId:$target) { ok message }
                }""",
                id=to_global_id("DocumentRelationshipType", rel.pk),
                **changes,
            )
            self.assertFalse(result["updateDocumentRelationship"]["ok"])
            self.assertEqual(
                result["updateDocumentRelationship"]["message"],
                "Annotation label not found",
            )
            rel.refresh_from_db()
            self.assertEqual(
                (rel.corpus_id, rel.annotation_label_id), (self.corpus.pk, label.pk)
            )

    def test_annotation_label_may_come_from_the_corpus(self):
        """The viewer sends the label with every edit, also when it is unchanged."""
        grant(self.editor, self.corpus, [P.CRUD])
        used, other, unrelated = (
            AnnotationLabel.objects.create(
                creator=self.owner, text=text, label_type=TOKEN_LABEL
            )
            for text in ("Used", "Other", "Unrelated")
        )
        self.labels.annotation_labels.add(used, other)
        row = Annotation.objects.create(
            document=self.doc,
            corpus=self.corpus,
            creator=self.editor,
            annotation_label=used,
            json={},
        )

        def update(label_pk, text):
            return self.execute(
                """mutation($id:String!, $label:String, $text:String) {
                    updateAnnotation(id:$id, annotationLabel:$label, longDescription:$text) { ok message }
                }""",
                id=to_global_id("AnnotationType", row.pk),
                label=to_global_id("AnnotationLabelType", label_pk),
                text=text,
            )["updateAnnotation"]

        for label, text in ((used, "First"), (other, "Second")):
            with self.subTest(label.text):
                self.assertEqual(update(label.pk, text)["message"], "Success")
                row.refresh_from_db()
                self.assertEqual(
                    (row.annotation_label, row.long_description), (label, text)
                )
        refused = update(unrelated.pk, "Third")
        self.assertFalse(refused["ok"])
        self.assertIn(REFERENCE_NOT_FOUND, refused["message"])
        self.assertEqual(refused, update(999_999, "Third"))
        row.refresh_from_db()
        self.assertEqual(
            (row.annotation_label, row.long_description), (other, "Second")
        )
        # A label that has left the set stays on the rows that carry it.
        self.labels.annotation_labels.remove(other)
        self.assertTrue(update(other.pk, "Fourth")["ok"])

        # Membership cannot override a screen on the label or its supplying set.
        with override_settings(WALLS_ENFORCE_WALLS=True):
            barriers.screen("Blocked label", [self.editor], [used])
            self.assertEqual(update(used.pk, "Fifth"), update(999_999, "Fifth"))
            self.labels.annotation_labels.add(unrelated)
            barriers.screen("Blocked set", [self.editor], [self.labels])
            self.assertEqual(update(unrelated.pk, "Sixth"), update(999_999, "Sixth"))
            row.refresh_from_db()
            self.assertEqual(
                (row.annotation_label, row.long_description), (other, "Fourth")
            )

    def test_public_extract_membership_needs_update(self):
        self.extract.documents.add(self.other)

        def change():
            return self.execute(
                """mutation($e:ID!, $d:ID!, $t:ID!) {
                    addDocsToExtract(extractId:$e,documentIds:[$d]) {ok}
                    removeDocsFromExtract(extractId:$e,documentIdsToRemove:[$t]) {ok idsRemoved}
                }""",
                e=to_global_id("ExtractType", self.extract.pk),
                d=to_global_id("DocumentType", self.doc.pk),
                t=to_global_id("DocumentType", self.other.pk),
            )

        self.assertFalse(any(res["ok"] for res in change().values()))
        self.assertEqual(list(self.extract.documents.all()), [self.other])
        grant(self.editor, self.extract, [P.UPDATE])
        self.assertTrue(all(res["ok"] for res in change().values()))
        self.assertEqual(list(self.extract.documents.all()), [self.doc])

    def test_upload_cannot_change_public_extract(self):
        result = self.execute(
            """mutation($e:ID!) {
                uploadDocument(base64FileString:"dGVzdA==", filename:"test.txt", title:"Test",
                    description:"", customMeta:{}, makePublic:false, addToExtractId:$e) {ok message}
            }""",
            e=to_global_id("ExtractType", self.extract.pk),
        )["uploadDocument"]
        self.assertTrue(result["ok"], result)
        self.assertIn("Adding to extract failed", result["message"])
        self.assertFalse(self.extract.documents.exists())

    def test_export_source_scope_applies_to_labels_rows_and_relationships(self):
        grant(self.editor, self.corpus, [P.READ])
        analyzer = Analyzer.objects.create(
            id="export-test", task_name="test.task", creator=self.owner
        )
        analysis = Analysis.objects.create(
            creator=self.owner, analyzer=analyzer, analyzed_corpus=self.corpus
        )
        private = AnnotationLabel.objects.create(
            creator=self.owner, text="Hidden", label_type=TOKEN_LABEL
        )
        common = AnnotationLabel.objects.create(
            creator=self.owner, text="Common", label_type=TOKEN_LABEL
        )
        self.labels.annotation_labels.add(common)

        def annotate(text, label=common, **source):
            return Annotation.objects.create(
                document=self.doc,
                corpus=self.corpus,
                creator=self.owner,
                annotation_label=label,
                raw_text=text,
                **source,
            )

        annotate("visible")
        hidden = annotate(
            "hidden", private, analysis=analysis, created_by_analysis=analysis
        )
        annotate("same label", created_by_analysis=analysis)
        self.extract.is_public = False
        self.extract.save()
        annotate("extract", created_by_extract=self.extract)
        rel = Relationship.objects.create(
            corpus=self.corpus,
            document=self.doc,
            creator=self.owner,
            relationship_label=private,
            created_by_analysis=analysis,
        )
        rel.source_annotations.add(hidden)
        export = UserExport.objects.create(name="Test", creator=self.editor)

        def labels():
            return build_label_lookups_task.run(
                self.corpus.pk, [analysis.pk], "ANALYSES_ONLY", export_id=export.pk
            )["text_labels"]

        self.assertNotIn(str(private.pk), labels())
        with build_corpus_v2_zip(
            self.corpus.pk,
            user_for_visibility=self.editor,
            analysis_pk_list=[analysis.pk],
            annotation_filter_mode=AnnotationFilterMode.CORPUS_LABELSET_PLUS_ANALYSES,
        ) as buf:
            with zipfile.ZipFile(buf) as archive:
                data = json.loads(archive.read("data.json"))
        self.assertNotIn(str(private.pk), data["text_labels"])
        self.assertFalse(data["relationships"])
        self.assertEqual(
            [
                a["rawText"]
                for doc in data["annotated_docs"].values()
                for a in doc["labelled_text"]
            ],
            ["visible"],
        )
        grant(self.editor, analysis, [P.READ])
        self.assertIn(str(private.pk), labels())
        grant(self.editor, analysis, [])
        self.assertNotIn(str(private.pk), labels())

    def test_readable_document_outside_corpus_cannot_receive_corpus_writes(self):
        grant(self.editor, self.corpus, [P.CRUD])
        outside = Document.objects.create(title="Outside", creator=self.editor)
        doc_id = to_global_id("DocumentType", outside.pk)
        writes = self.execute(
            """mutation($c: ID!, $d: ID!, $corpus: String!, $doc: String!) {
                createNote(corpusId:$c, documentId:$d, title:"note", content:"body") { ok }
                updateDocumentSummary(corpusId:$c, documentId:$d, newContent:"body") { ok }
                createThread(corpusId:$corpus, documentId:$doc, title:"thread", initialMessage:"body") { ok }
            }""",
            c=self.c,
            d=doc_id,
            corpus=self.c,
            doc=doc_id,
        )
        for key, payload in writes.items():
            self.assertIs(payload["ok"], False, key)
        for doc, allowed in ((outside, False), (self.doc, True)):
            ok, _ = MetadataService.check_metadata_mutation_permission(
                self.editor, doc.pk, self.corpus.pk
            )
            self.assertEqual(ok, allowed)

    def test_corpus_editor_needs_labelset_update_to_extend_shared_vocabulary(self):
        grant(self.editor, self.corpus, [P.CRUD])

        def add_label():
            return self.execute(
                """mutation($c:String!) {
                    smartLabelSearchOrCreate(corpusId:$c, searchTerm:"New", labelType:"TOKEN_LABEL",
                        createIfNotFound:true) { ok }
                }""",
                c=self.c,
            )["smartLabelSearchOrCreate"]["ok"]

        grant(self.editor, self.labels, [P.READ])
        self.assertFalse(add_label())
        self.assertFalse(self.labels.annotation_labels.exists())
        grant(self.editor, self.labels, [P.READ, P.UPDATE])
        self.assertTrue(add_label())
        self.assertEqual(self.labels.annotation_labels.get().text, "New")

    def test_public_extract_does_not_disclose_or_copy_private_fieldset(self):
        extract_id = to_global_id("ExtractType", self.extract.pk)

        def read():
            return self.execute(
                """query($id:ID!) {
                    extract(id:$id) { fieldset { id } }
                    compareExtracts(extractAId:$id, extractBId:$id) { extractA { id } }
                }""",
                id=extract_id,
            )

        def clone():
            return self.execute(
                """mutation($id:ID!) {
                    createExtractIteration(sourceExtractId:$id, axis:"FIELDSET") { ok }
                }""",
                id=extract_id,
            )["createExtractIteration"]["ok"]

        self.assertEqual(
            read(), {"extract": {"fieldset": None}, "compareExtracts": None}
        )
        self.assertFalse(clone())
        self.assertFalse(Fieldset.objects.filter(creator=self.editor).exists())
        grant(self.editor, self.extract.fieldset, [P.READ])
        self.assertIsNotNone(read()["extract"]["fieldset"])
        self.assertTrue(clone())

    def test_column_changes_need_write_access_to_the_fieldset(self):
        fields = self.extract.fieldset

        def create():
            return self.execute(
                """mutation($id:ID!) {
                    createColumn(fieldsetId:$id, name:"Column", query:"Text", outputType:"str") { ok }
                }""",
                id=to_global_id("FieldsetType", fields.pk),
            )["createColumn"]["ok"]

        grant(self.editor, fields, [P.READ])
        self.assertFalse(create())
        self.assertFalse(fields.columns.exists())
        grant(self.editor, fields, [P.READ, P.UPDATE])
        self.assertTrue(create())
        column = fields.columns.get()
        grant(self.editor, fields, [P.READ])
        result = self.execute(
            """mutation($id:ID!) { deleteColumn(id:$id) { ok } }""",
            id=to_global_id("ColumnType", column.pk),
        )
        self.assertFalse(result["deleteColumn"]["ok"])
        self.assertTrue(fields.columns.exists())

    def test_extract_cannot_move_away_from_its_corpus_bound_fieldset(self):
        grant(self.editor, self.corpus, [P.READ])
        fields = Fieldset.objects.create(
            name="Bound", creator=self.editor, corpus=self.corpus
        )
        target = Corpus.objects.create(title="Target", creator=self.editor)
        grant(self.editor, self.extract, [P.READ, P.UPDATE])

        def update(corpus, fieldset=None):
            return self.execute(
                """mutation($id:ID!, $c:ID!, $f:ID) {
                    updateExtract(id:$id, corpusId:$c, fieldsetId:$f) { ok }
                }""",
                id=to_global_id("ExtractType", self.extract.pk),
                c=to_global_id("CorpusType", corpus.pk),
                f=to_global_id("FieldsetType", fieldset.pk) if fieldset else None,
            )["updateExtract"]["ok"]

        self.assertFalse(update(target, fields))
        self.assertTrue(update(self.corpus, fields))
        self.assertFalse(update(target))
        self.extract.refresh_from_db()
        self.assertEqual(self.extract.corpus, self.corpus)
        self.assertEqual(self.extract.fieldset, fields)

    def test_extract_creator_cannot_start_with_a_revoked_fieldset(self):
        extract = Extract.objects.create(
            creator=self.editor, name="Pending", fieldset=self.extract.fieldset
        )
        with self.captureOnCommitCallbacks() as callbacks:
            result = self.execute(
                """mutation($id:ID!) { startExtract(extractId:$id) { ok } }""",
                id=to_global_id("ExtractType", extract.pk),
            )
        self.assertFalse(result["startExtract"]["ok"])
        self.assertFalse(callbacks)
        extract.refresh_from_db()
        self.assertIsNone(extract.started)

    def test_worker_rechecks_fieldset_before_processing(self):
        self.extract.documents.add(self.doc)
        grant(self.editor, self.extract, [P.UPDATE])
        grant(self.editor, self.extract.fieldset, [P.READ])
        grant(self.editor, self.extract.fieldset, [])
        with patch(
            "opencontractserver.tasks.extract_orchestrator_tasks.dispatch_extract_cells"
        ) as dispatch:
            run_extract.run(self.extract.pk, self.editor.pk)
            dispatch.assert_not_called()
        self.extract.refresh_from_db()
        self.assertIsNone(self.extract.started)

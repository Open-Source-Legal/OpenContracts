"""Permission checks on destinations and references submitted to mutations."""

from types import SimpleNamespace

from django.test import TestCase

from config.graphql.schema import schema
from opencontractserver.annotations.models import (
    RELATIONSHIP_LABEL,
    AnnotationLabel,
    LabelSet,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import (
    Document,
    DocumentPath,
    DocumentRelationship,
)
from opencontractserver.extracts.models import Extract, Fieldset
from opencontractserver.tests.helpers import use_legacy_document_paths
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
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

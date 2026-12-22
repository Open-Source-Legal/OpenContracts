"""Renaming and deleting labels that other people's content carries."""

from django.test import TestCase

from opencontractserver.annotations.models import (
    Annotation,
    AnnotationLabel,
    LabelSet,
)
from opencontractserver.annotations.services import LabelService
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.tests.helpers import execute_as
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)

DELETE = "mutation ($id: String!) { deleteAnnotationLabel(id: $id) { ok message } }"
DELETE_MANY = """
    mutation ($ids: [String]!) {
        deleteMultipleAnnotationLabels(annotationLabelIdsToDelete: $ids) {
            ok message
        }
    }
"""
RENAME = """
    mutation ($id: String!, $text: String) {
        updateAnnotationLabel(id: $id, text: $text) { ok message }
    }
"""


class LabelChangeTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="owner")
        self.uploader = User.objects.create_user(username="uploader")
        self.label_set = LabelSet.objects.create(title="Terms", creator=self.owner)
        self.corpus = Corpus.objects.create(
            title="Matter", creator=self.owner, label_set=self.label_set
        )
        grant(self.uploader, self.corpus, [P.READ, P.CREATE, P.UPDATE])
        self.document = self.corpus.add_document(
            document=Document.objects.create(title="Doc", creator=self.owner),
            user=self.owner,
        )[0]
        # Ingesting a document adds its labels to the set the corpus uses.
        self.label = self.corpus.ensure_label_and_labelset(
            label_text="Party", creator_id=self.uploader.pk
        )

    def annotate(self, label, user, **fields):
        return Annotation.objects.create(
            annotation_label=label,
            creator=user,
            raw_text="Acme",
            **{"document": self.document, "corpus": self.corpus, **fields},
        )

    def gid(self, label):
        return to_global_id("AnnotationLabelType", label.pk)

    def delete(self, user, label):
        return execute_as(user, DELETE, id=self.gid(label))["deleteAnnotationLabel"]

    def rename(self, user, label, text="Renamed"):
        return execute_as(user, RENAME, id=self.gid(label), text=text)[
            "updateAnnotationLabel"
        ]

    def assertKept(self, label, *annotations):
        text = label.text
        label.refresh_from_db()
        self.assertEqual(label.text, text)
        for annotation in annotations:
            annotation.refresh_from_db()

    def test_label_in_someone_elses_set_stays(self):
        annotation = self.annotate(self.label, self.owner)
        for change in (self.delete, self.rename):
            with self.subTest(change=change.__name__):
                result = change(self.uploader, self.label)
                self.assertFalse(result["ok"])
                self.assertEqual(result["message"], LabelService.IN_USE)
        self.assertKept(self.label, annotation)

    def test_label_on_rows_elsewhere_stays(self):
        """Taking the label out of the set does not take it off the annotations."""
        annotation = self.annotate(self.label, self.owner)
        self.label_set.annotation_labels.remove(self.label)
        self.assertFalse(self.delete(self.uploader, self.label)["ok"])
        self.assertKept(self.label, annotation)

    def test_label_on_parser_output_stays(self):
        label = AnnotationLabel.objects.create(text="Header", creator=self.owner)
        annotation = self.annotate(label, self.owner, structural=True)
        self.assertFalse(self.delete(self.owner, label)["ok"])
        self.assertKept(label, annotation)

    def test_owner_changes_labels_across_their_own_content(self):
        label = AnnotationLabel.objects.create(text="Term", creator=self.owner)
        self.label_set.annotation_labels.add(label)
        annotation = self.annotate(label, self.uploader)
        self.assertTrue(self.rename(self.owner, label)["ok"])
        label.refresh_from_db()
        self.assertEqual(label.text, "Renamed")
        self.assertTrue(self.delete(self.owner, label)["ok"])
        self.assertFalse(Annotation.objects.filter(pk=annotation.pk).exists())

    def test_read_only_labels_are_refused_everywhere(self):
        label = AnnotationLabel.objects.create(
            text="Built in", creator=self.owner, read_only=True
        )
        many = execute_as(self.owner, DELETE_MANY, ids=[self.gid(label)])
        for result in (
            self.delete(self.owner, label),
            self.rename(self.owner, label),
            many["deleteMultipleAnnotationLabels"],
        ):
            self.assertFalse(result["ok"])
            self.assertIn("read-only", result["message"])
        self.assertKept(label)

    def test_hidden_missing_and_foreign_labels_look_the_same(self):
        hidden = AnnotationLabel.objects.create(text="Hidden", creator=self.owner)
        public = AnnotationLabel.objects.create(
            text="Public", creator=self.owner, is_public=True, read_only=True
        )
        missing = AnnotationLabel(pk=999_999_999)
        for label in (hidden, public, missing):
            for change in (self.delete, self.rename):
                self.assertEqual(
                    change(self.uploader, label)["message"], LabelService.NOT_FOUND
                )

    def test_malformed_id_is_reported_as_missing(self):
        result = execute_as(self.owner, DELETE, id="not-an-id")
        self.assertEqual(
            result["deleteAnnotationLabel"],
            {"ok": False, "message": LabelService.NOT_FOUND},
        )

    def test_bulk_delete_is_all_or_nothing(self):
        free = AnnotationLabel.objects.create(text="Free", creator=self.uploader)
        result = LabelService.delete_labels(self.uploader, [free.pk, self.label.pk])
        self.assertEqual(result.error, LabelService.IN_USE)
        self.assertKept(free)
        self.assertEqual(
            LabelService.delete_labels(self.uploader, [free.pk, free.pk]).value, 1
        )

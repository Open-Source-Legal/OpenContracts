"""Renaming and deleting labels that other people's content carries."""

from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from config.ratelimit.engine import parse_rate
from config.ratelimit.rates import RateLimits, get_tier_adjusted_rate
from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import (
    Annotation,
    AnnotationLabel,
    LabelSet,
    Relationship,
)
from opencontractserver.annotations.services import AnnotationService, LabelService
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentRelationship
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

    def test_label_on_parser_output_is_renamed_but_stays(self):
        label = AnnotationLabel.objects.create(text="Header", creator=self.owner)
        annotation = self.annotate(label, self.owner, structural=True)
        self.assertTrue(self.rename(self.owner, label)["ok"])
        label.refresh_from_db()
        self.assertFalse(self.delete(self.owner, label)["ok"])
        self.assertKept(label, annotation)

    def test_label_on_rows_its_creator_cannot_delete_stays(self):
        """Rights on the corpus do not delete work on a document or in an analysis."""
        grant(self.uploader, self.corpus, [P.CRUD])
        own = self.corpus.add_document(
            document=Document.objects.create(title="Own", creator=self.uploader),
            user=self.uploader,
        )[0]
        analyzer = Analyzer.objects.create(id="a", task_name="a", creator=self.owner)
        private = Analysis.objects.create(
            analyzer=analyzer, analyzed_corpus=self.corpus, creator=self.owner
        )
        for model, field, on in (
            (Annotation, "annotation_label", {"document": self.document}),
            (
                Annotation,
                "annotation_label",
                {"document": own, "created_by_analysis": private},
            ),
            (Relationship, "relationship_label", {"document": self.document}),
            (
                DocumentRelationship,
                "annotation_label",
                {"source_document": own, "target_document": self.document},
            ),
        ):
            label = AnnotationLabel.objects.create(text="Mine", creator=self.uploader)
            row = model.objects.create(
                corpus=self.corpus, creator=self.owner, **{field: label}, **on
            )
            with self.subTest(model=model.__name__, on=on):
                # A new name does not touch the row, so the corpus is enough.
                self.assertTrue(self.rename(self.uploader, label, "Mine")["ok"])
                self.assertFalse(self.delete(self.uploader, label)["ok"])
                self.assertKept(label, row)

    def test_the_corpus_tree_is_not_walked(self):
        label = AnnotationLabel.objects.create(text="Own", creator=self.owner)
        with CaptureQueriesContext(connection) as queries:
            self.assertTrue(self.delete(self.owner, label)["ok"])
        self.assertNotIn("RECURSIVE", str(queries.captured_queries))

    @override_settings(RATELIMIT_DISABLE=False)
    @patch("config.ratelimit.engine.time")
    def test_each_attempt_counts_once_against_the_limit(self, clock):
        # The counter starts again with every minute on the clock.
        clock.time.return_value = 1_000_000.0
        own = AnnotationLabel.objects.create(text="Own", creator=self.uploader)
        limit, _ = parse_rate(
            get_tier_adjusted_rate(self.uploader, RateLimits.WRITE_MEDIUM)
        )
        for label, ok in ((own, True), (self.label, False)):
            with self.subTest(ok=ok):
                cache.clear()
                self.addCleanup(cache.clear)
                for _ in range(limit):
                    self.assertEqual(self.rename(self.uploader, label)["ok"], ok)
                with self.assertRaisesMessage(AssertionError, "Limit exceeded"):
                    self.rename(self.uploader, label)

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
        many = execute_as(self.owner, DELETE_MANY, ids=[None])
        self.assertFalse(many["deleteMultipleAnnotationLabels"]["ok"])

    def test_a_right_to_change_without_reading_opens_no_label(self):
        """Neither on the corpus whose rows carry the label nor on the document."""
        other = Corpus.objects.create(title="Hidden", creator=self.owner)
        document = other.add_document(
            document=Document.objects.create(title="Hidden", creator=self.owner),
            user=self.owner,
        )[0]
        for change, right in ((self.rename, P.UPDATE), (self.delete, P.DELETE)):
            for held in ([right], [P.READ, right]):
                label = AnnotationLabel.objects.create(text="L", creator=self.uploader)
                row = self.annotate(label, self.owner, corpus=other, document=document)
                for parent in (other, document):
                    grant(self.uploader, parent, held)
                with self.subTest(change=change.__name__, held=held):
                    ok = P.READ in held
                    self.assertEqual(change(self.uploader, label)["ok"], ok)
                    if not ok:
                        self.assertKept(label, row)

    def test_bulk_delete_is_all_or_nothing(self):
        free = AnnotationLabel.objects.create(text="Free", creator=self.uploader)
        result = LabelService.delete_labels(self.uploader, [free.pk, self.label.pk])
        self.assertEqual(result.error, LabelService.IN_USE)
        self.assertKept(free)
        self.assertEqual(
            LabelService.delete_labels(self.uploader, [free.pk, free.pk]).value, 1
        )


class NoSuchThingTests(TestCase):
    """What an agent or an import may pass on: an ID that is none, or nothing."""

    def test_a_service_says_no(self):
        owner = User.objects.create_user(username="owner")
        corpus = Corpus.objects.create(title="Deals", creator=owner)
        self.assertFalse(LabelService.can_use_label(owner, corpus, "no number"))
        self.assertIsNone(
            AnnotationService.creation_parents(owner, corpus.pk, "no number")
        )
        self.assertFalse(AnnotationService.valid_endpoints(owner, None, corpus, []))

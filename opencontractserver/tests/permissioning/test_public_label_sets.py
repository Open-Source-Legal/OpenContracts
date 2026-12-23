"""A public corpus shows its label set and the labels in it. Nothing more."""

from typing import ClassVar

from django.contrib.auth.models import AnonymousUser
from django.db.models import Q
from django.test import TestCase
from walls import barriers

from opencontractserver.annotations.models import (
    TOKEN_LABEL,
    AnnotationLabel,
    LabelSet,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.shared.services.authorization.standard import authorized
from opencontractserver.shared.services.base import BaseService
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.permissioning.test_ethical_walls import enforced
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id

LABELS = """
    query ($corpus: ID!, $set: ID!, $label: ID!) {
        corpus(id: $corpus) {
            labelSet {
                title myPermissions
                annotationLabels { edges { node { text myPermissions } } }
            }
        }
        labelset(id: $set) { title }
        annotationLabel(id: $label) { text }
    }
"""


@enforced
class PublicLabelSetTests(TestCase):
    owner: ClassVar[User]
    reader: ClassVar[User]
    labels: ClassVar[LabelSet]
    label: ClassVar[AnnotationLabel]
    unused: ClassVar[AnnotationLabel]
    corpus: ClassVar[Corpus]

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username="label-owner")
        cls.reader = User.objects.create_user(username="label-reader")
        cls.labels = LabelSet.objects.create(title="Clauses", creator=cls.owner)
        cls.label, cls.unused = (
            AnnotationLabel.objects.create(
                text=text, label_type=TOKEN_LABEL, creator=cls.owner
            )
            for text in ("Indemnity", "Not in the set")
        )
        cls.labels.annotation_labels.add(cls.label)
        cls.corpus = Corpus.objects.create(
            title="Published", creator=cls.owner, label_set=cls.labels, is_public=True
        )

    def reach(self, user, row, action=P.READ) -> bool:
        """The list filter and the single check, which must agree."""
        rows = type(row).objects.filter(pk=row.pk)
        listed = rows.filter(authorized(type(row), user, action)).exists()
        self.assertEqual(BaseService.user_has(row, user, action), listed)
        return listed

    def test_readers_and_visitors_read_the_labels(self):
        for user in (self.reader, AnonymousUser()):
            with self.subTest(user=str(user)):
                self.assertTrue(self.reach(user, self.labels))
                self.assertTrue(self.reach(user, self.label))
                self.assertFalse(self.reach(user, self.unused))
                for action in (P.UPDATE, P.DELETE):
                    self.assertFalse(self.reach(user, self.labels, action))
                    self.assertFalse(self.reach(user, self.label, action))

                data = execute_as(
                    user,
                    LABELS,
                    corpus=to_global_id("CorpusType", self.corpus.pk),
                    set=to_global_id("LabelSetType", self.labels.pk),
                    label=to_global_id("AnnotationLabelType", self.label.pk),
                )
                shown = data["corpus"]["labelSet"]
                self.assertEqual(shown["title"], "Clauses")
                self.assertEqual(shown["myPermissions"], ["read_labelset"])
                self.assertEqual(
                    [edge["node"] for edge in shown["annotationLabels"]["edges"]],
                    [{"text": "Indemnity", "myPermissions": ["read_annotationlabel"]}],
                )
                self.assertEqual(data["labelset"], {"title": "Clauses"})
                self.assertEqual(data["annotationLabel"], {"text": "Indemnity"})

    def test_it_ends_when_no_public_corpus_uses_the_set(self):
        rows = (self.labels, self.label)
        other = Corpus.objects.create(
            title="Also", creator=self.owner, label_set=self.labels, is_public=True
        )
        self.corpus.is_public = False
        self.corpus.save()
        self.assertEqual([self.reach(self.reader, row) for row in rows], [True] * 2)
        other.delete()
        self.assertEqual([self.reach(self.reader, row) for row in rows], [False] * 2)
        self.assertEqual([self.reach(self.owner, row) for row in rows], [True] * 2)

    def test_a_wall_around_the_corpus_or_the_set_still_applies(self):
        for walled in (self.corpus, self.labels):
            with self.subTest(walled=str(walled)):
                wall = barriers.screen(
                    f"Conflict {walled.pk}",
                    parties=[self.reader],
                    objects=[walled],
                    reference="CONF-3",
                )
                self.assertFalse(self.reach(self.reader, self.labels))
                self.assertTrue(self.reach(self.owner, self.labels))
                wall.delete()

    def test_other_models_get_no_extra_rule(self):
        """The rule adds a subquery, so only label models may carry it."""
        sql = str(Corpus.objects.filter(authorized(Corpus, self.reader, P.READ)).query)
        self.assertNotIn("labelset", sql.lower().split("where")[1])
        self.assertIsInstance(authorized(LabelSet, self.reader, P.READ), Q)

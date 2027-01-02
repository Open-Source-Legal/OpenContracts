"""A public corpus shows its label set and the labels in it. Nothing more."""

import json
from typing import ClassVar

from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.db.models import Q
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from walls import barriers

from opencontractserver.annotations.models import (
    TOKEN_LABEL,
    AnnotationLabel,
    LabelSet,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.mcp.resources import get_corpus_resource
from opencontractserver.mcp.tools import get_corpus_info
from opencontractserver.shared.services.authorization.standard import by_own_rights
from opencontractserver.shared.services.base import BaseService
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.permissioning.test_ethical_walls import enforced
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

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
        listed = rows.filter(by_own_rights(type(row), user, action)).exists()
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
                for row in (self.labels, self.label):
                    self.assertFalse(self.reach(self.reader, row))
                    self.assertTrue(self.reach(self.owner, row))
                wall.delete()

    def test_a_list_asks_for_the_rule_once(self):
        """``myPermissions`` of a list costs the same for two sets and for eight."""

        def queries(expected):
            with CaptureQueriesContext(connection) as captured:
                data = execute_as(
                    self.reader,
                    """{ corpuses { edges { node { labelSet { myPermissions } } } }
                         labelsets { edges { node { title myPermissions } } } }""",
                )
            for shown in (
                [
                    label_set
                    for edge in data["corpuses"]["edges"]
                    if (label_set := edge["node"]["labelSet"])
                ],
                # A fresh database also holds the install-wide default set.
                [
                    {"myPermissions": edge["node"]["myPermissions"]}
                    for edge in data["labelsets"]["edges"]
                    if edge["node"]["title"] in ("Clauses", "More")
                ],
            ):
                self.assertEqual(
                    shown, [{"myPermissions": ["read_labelset"]}] * expected
                )
            return len(captured)

        def publish(count):
            for number in range(count):
                Corpus.objects.create(
                    title=f"Published {count}-{number}",
                    creator=self.owner,
                    is_public=True,
                    label_set=LabelSet.objects.create(title="More", creator=self.owner),
                )

        publish(1)
        queries(2)  # Fills the caches that outlive a request.
        few = queries(2)
        publish(6)
        self.assertEqual(queries(8), few)

    def test_a_check_for_a_write_right_does_not_ask(self):
        # Without walls: a wall around the corpus of a set does concern the check.
        with (
            override_settings(WALLS_ENFORCE_WALLS=False),
            CaptureQueriesContext(connection) as captured,
        ):
            BaseService.user_has(self.labels, self.reader, P.UPDATE)
        self.assertNotIn("corpuses_corpus", str(captured.captured_queries))

    def test_mcp_names_a_set_only_to_those_who_may_read_it(self):
        slug, creator = str(self.corpus.slug), str(self.owner.slug)

        def shown(user):
            resource = json.loads(get_corpus_resource(f"{creator}/{slug}", user=user))[
                "label_set"
            ]
            info = get_corpus_info(slug, creator, user=user)
            return resource and resource["title"], info["label_set"]["title"]

        self.assertEqual(shown(self.reader), ("Clauses", "Clauses"))
        self.corpus.is_public = False
        self.corpus.save()
        set_permissions_for_obj_to_user(self.reader, self.corpus, [P.READ])
        self.assertEqual(shown(self.reader), (None, ""))
        self.assertEqual(shown(self.owner), ("Clauses", "Clauses"))

    def test_other_models_get_no_extra_rule(self):
        """The rule adds a subquery, so only label models may carry it."""
        sql = str(
            Corpus.objects.filter(by_own_rights(Corpus, self.reader, P.READ)).query
        )
        self.assertNotIn("labelset", sql.lower().split("where")[1])
        self.assertIsInstance(by_own_rights(LabelSet, self.reader, P.READ), Q)

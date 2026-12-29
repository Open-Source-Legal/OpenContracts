"""``BaseService.get_or_none`` for a change: one question, and nothing to learn from a no."""

import re
from types import SimpleNamespace
from typing import ClassVar

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from opencontractserver.annotations.models import Annotation
from opencontractserver.badges.models import Badge
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.shared.refusals import Refusals
from opencontractserver.shared.request_memo import answering
from opencontractserver.shared.services.base import BaseService
from opencontractserver.tests.helpers import execute_as
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)

MISSING = 999_999_999


class ChangeLookupTests(TestCase):
    owner: ClassVar[User]
    reader: ClassVar[User]
    corpus: ClassVar[Corpus]
    hidden: ClassVar[Corpus]

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user("lookup-owner")
        cls.reader = User.objects.create_user("lookup-reader")
        cls.corpus = Corpus.objects.create(title="Shared", creator=cls.owner)
        cls.hidden = Corpus.objects.create(title="Hidden", creator=cls.owner)
        grant(cls.reader, cls.corpus, [P.READ])

    def look_up(self, model, pk, user, action):
        """The row, and the SQL until the answer, without numbers. The audit trail is
        written after it."""
        with Refusals().collecting(), answering(SimpleNamespace()):
            with CaptureQueriesContext(connection) as asked:
                found = BaseService.get_or_none(model, pk, user, action)
        return found, [re.sub(r"\d+", "?", query["sql"]) for query in asked]

    def badge_of(self, corpus):
        return Badge.objects.create(
            name=corpus.title,
            description="Awarded in a matter",
            icon="Award",
            badge_type="CORPUS",
            corpus=corpus,
            creator=self.owner,
        )

    def test_hidden_and_missing_take_the_same_query(self):
        document = Document.objects.create(title="Hidden", creator=self.owner)
        annotation = Annotation.objects.create(
            document=document, corpus=self.hidden, creator=self.owner, page=0
        )
        badge = self.badge_of(self.hidden)
        for row in (self.hidden, document, annotation, badge):
            for action in (P.READ, P.UPDATE, P.DELETE):
                with self.subTest(model=type(row).__name__, action=action):
                    # Fills what does not depend on the row, such as content types.
                    self.look_up(type(row), MISSING, self.reader, action)
                    hidden = self.look_up(type(row), row.pk, self.reader, action)
                    missing = self.look_up(type(row), MISSING, self.reader, action)
                    self.assertEqual(hidden, missing)
                    self.assertIsNone(hidden[0])
                    self.assertEqual(len(hidden[1]), 1)

    def test_reading_is_not_enough_for_a_change(self):
        found, _ = self.look_up(Corpus, self.corpus.pk, self.reader, P.READ)
        self.assertEqual(found, self.corpus)
        self.assertIsNone(
            self.look_up(Corpus, self.corpus.pk, self.reader, P.UPDATE)[0]
        )
        grant(self.reader, self.corpus, [P.READ, P.UPDATE])
        found, _ = self.look_up(Corpus, self.corpus.pk, self.reader, P.UPDATE)
        self.assertEqual(found, self.corpus)
        self.assertIsNone(
            self.look_up(Corpus, self.corpus.pk, self.reader, P.DELETE)[0]
        )

    def test_a_mutation_answers_alike_for_all_that_it_refuses(self):
        """Readable but not to be changed, hidden, and missing."""
        mutation = """mutation($id: ID!) {
            deleteBadge(badgeId: $id) { ok message }
        }"""
        badges = [self.badge_of(self.corpus), self.badge_of(self.hidden)]
        answers = [
            execute_as(self.reader, mutation, id=to_global_id("BadgeType", pk))
            for pk in (*[badge.pk for badge in badges], MISSING)
        ]
        self.assertEqual(answers[0], answers[1])
        self.assertEqual(answers[1], answers[2])
        self.assertFalse(answers[0]["deleteBadge"]["ok"])
        self.assertEqual(Badge.objects.filter(pk__in=[b.pk for b in badges]).count(), 2)

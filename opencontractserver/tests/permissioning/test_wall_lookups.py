"""What is behind a wall is looked up once, and lists give the same answers for it."""

from collections import Counter
from itertools import product
from typing import Any
from unittest.mock import patch

from django.db import connection
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext
from walls import barriers
from walls.models import WallObject

from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import Annotation, Note, Relationship
from opencontractserver.conversations.models import ChatMessage, Conversation
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.extracts.models import Datacell
from opencontractserver.shared.request_memo import answering, forget_memos
from opencontractserver.shared.services.authorization import ethical_walls
from opencontractserver.shared.services.base import BaseService
from opencontractserver.tests.permissioning.test_ethical_wall_surfaces import (
    SurfaceCase,
)
from opencontractserver.tests.permissioning.test_ethical_walls import enforced
from opencontractserver.types.enums import PermissionTypes as P

MODELS: tuple[Any, ...] = (
    Corpus,
    Document,
    Annotation,
    Relationship,
    Note,
    Conversation,
    ChatMessage,
    Analysis,
    Datacell,
)


@enforced
class WallLookupTests(SurfaceCase):
    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        for user in (cls.owner, cls.conflicted):
            for document in (cls.document, cls.sibling, cls.other_document):
                Note.objects.create(title="Note", document=document, creator=user)
            ChatMessage.objects.create(
                conversation=cls.thread, msg_type="HUMAN", content="Hm", creator=user
            )
        Analysis.objects.create(
            analyzer=Analyzer.objects.create(
                id="lookup", task_name="not.used", creator=cls.conflicted
            ),
            creator=cls.conflicted,
        ).analyzed_documents.add(cls.document)

    def lists(self, user) -> dict[str, set[Any]]:
        with answering(RequestFactory().get("/")):
            return {
                f"{model.__name__} {action.value}": set(
                    BaseService.allowed(model.objects.all(), user, action).values_list(
                        "pk", flat=True
                    )
                )
                for model in MODELS
                for action in (P.READ, P.UPDATE, P.DELETE)
            }

    def test_lists_are_the_same_with_ids_and_with_subqueries(self):
        """Above the limit the IDs are not put into the query."""
        frozen = ["documents.update_document", "documents.remove_document"]
        corpora, documents = [self.matter], [self.document, self.other_document]
        parties = [self.conflicted]
        for wall in (
            lambda: barriers.screen("Matter", parties, corpora),
            lambda: barriers.screen("Documents", parties, documents),
            lambda: barriers.restrict("Team", [self.owner], corpora + documents),
            lambda: barriers.hold("Hold", documents, frozen),
            lambda: barriers.hold("Matter hold", corpora, frozen),
        ):
            open_lists = self.lists(self.conflicted)
            raised = wall()
            with self.subTest(raised.name):
                known = self.lists(self.conflicted)
                self.assertNotEqual(known, open_lists)
                for limit in (0, 1):
                    with patch.object(ethical_walls, "MAX_WALLED_IDS", limit):
                        self.assertEqual(self.lists(self.conflicted), known)
            raised.delete()

    def test_a_request_looks_them_up_once_and_a_large_wall_stays_a_subquery(self):
        barriers.screen("S", [self.conflicted], [self.matter])
        rows = Annotation.objects.visible_to_user(self.conflicted)

        def lookups(repeat: int) -> tuple[int, str]:
            """How often walls are asked about, and the SQL of the last list."""
            with (
                answering(RequestFactory().get("/")),
                CaptureQueriesContext(connection) as queries,
            ):
                for _ in range(repeat):
                    rows = Annotation.objects.visible_to_user(self.conflicted)
                    self.assertFalse(rows.exists())
            asked = [q["sql"] for q in queries if "walls_" in q["sql"]]
            return len(asked), str(rows.query)

        once, sql = lookups(1)
        self.assertNotIn("walls_", sql)
        self.assertEqual(lookups(3), (once, sql))
        with patch.object(ethical_walls, "MAX_WALLED_IDS", 0):
            many, sql = lookups(3)
            self.assertIn("walls_", sql)
            self.assertGreater(many, 3)
        self.assertFalse(rows.exists())

    def test_a_wall_around_many_rows_lists_none_of_them(self):
        # Most IDs are numbers, and that of an analyzer is text.
        analyzers = [
            Analyzer.objects.create(
                id=f"task.{name}", task_name=name, creator=self.conflicted
            )
            for name in "ab"
        ]
        kinds: tuple[list[Any], ...] = ([self.matter, self.other_matter], analyzers)
        for rows, limit in product(kinds, (2, 1)):
            wall = barriers.screen("S", [self.conflicted], rows)
            with (
                self.subTest(model=type(rows[0]), limit=limit),
                patch.object(ethical_walls, "MAX_WALLED_IDS", limit),
                answering(RequestFactory().get("/")),
            ):
                found = BaseService.filter_visible(type(rows[0]), self.conflicted)
                self.assertFalse(found.filter(pk__in=[row.pk for row in rows]).exists())
                by_query = "walls_wallobject" in str(found.query)
                self.assertEqual(by_query, limit < len(rows))
            wall.delete()

    def test_a_wall_around_something_that_is_no_id(self):
        """Somebody can type anything into the admin site. It names no row."""
        wall = barriers.screen("S", [self.conflicted], [self.matter])
        named = wall.protected_objects.get()
        other = str(self.other_matter.pk)
        for text in ("x", "", f"0{other}", f"{other} ", f"{other}\n", "9" * 30):
            WallObject.objects.create(
                wall=wall, content_type=named.content_type, object_pk=text
            )
        for limit in (1000, 1):
            with (
                self.subTest(limit=limit),
                patch.object(ethical_walls, "MAX_WALLED_IDS", limit),
                answering(RequestFactory().get("/")),
            ):
                self.assertFalse(self.sees(self.conflicted, self.matter))
                self.assertTrue(self.sees(self.conflicted, self.other_matter))
        named.delete()
        with answering(RequestFactory().get("/")):
            self.assertTrue(self.sees(self.conflicted, self.matter))

    def test_a_change_of_rights_forgets_them(self):
        with answering(RequestFactory().get("/")):
            self.assertTrue(self.sees(self.conflicted, self.matter))
            barriers.screen("S", [self.conflicted], [self.matter])
            forget_memos()
            self.assertFalse(self.sees(self.conflicted, self.matter))
            barriers.screen("T", [self.conflicted], [self.other_matter])
            self.assertTrue(self.sees(self.conflicted, self.other_matter))
            forget_memos()
            self.assertFalse(self.sees(self.conflicted, self.other_matter))

    def test_each_model_starts_from_what_was_found_for_its_parents(self):
        """Who is behind which wall is asked once, and no lookup repeats another."""
        parties = [self.conflicted]
        barriers.screen("Matter", parties, [self.matter])
        barriers.screen("Document", parties, [self.other_document])
        barriers.hold("Hold", [self.sibling], ["documents.update_document"])
        with (
            answering(RequestFactory().get("/")),
            CaptureQueriesContext(connection) as queries,
        ):
            for model in MODELS:
                for action in (P.READ, P.UPDATE, P.DELETE):
                    rows = model.objects.all()
                    str(BaseService.allowed(rows, self.conflicted, action).query)
        asked = [query["sql"] for query in queries]
        self.assertEqual(len([sql for sql in asked if '"walls_wall"' in sql]), 1)
        repeated = [sql for sql, times in Counter(asked).items() if times > 1]
        self.assertEqual(repeated, [])

    def test_a_check_goes_by_what_a_list_has_found(self):
        barriers.screen("Matter", [self.conflicted], [self.matter])
        with answering(RequestFactory().get("/")):
            self.assertFalse(self.sees(self.conflicted, self.matter))
            str(Document.objects.visible_to_user(self.conflicted).query)
            with CaptureQueriesContext(connection) as queries:
                for document in (self.document, self.sibling, self.other_document):
                    walled = ethical_walls.walled(self.conflicted, document, P.READ)
                    self.assertEqual(walled, document != self.other_document)
        self.assertEqual(len(queries), 0)

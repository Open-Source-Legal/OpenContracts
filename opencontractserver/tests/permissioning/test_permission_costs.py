"""What permission checks cost, and that the cheap forms give the same answers."""

from types import SimpleNamespace
from typing import ClassVar

from django.contrib.auth.models import Group
from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from walls.shortcuts import assign_perm

from opencontractserver.annotations.models import Annotation
from opencontractserver.corpuses.models import Corpus, CorpusFolder
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.shared.request_memo import request_memo
from opencontractserver.shared.services.authorization.standard import (
    is_locked_by_other,
    readable_rows,
)
from opencontractserver.shared.services.base import BaseService
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.permissioning import get_users_permissions_for_obj


class PermissionCostTests(TestCase):
    owner: ClassVar[User]
    member: ClassVar[User]
    corpus: ClassVar[Corpus]
    document: ClassVar[Document]

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username="cost-owner")
        cls.member = User.objects.create_user(username="cost-member")
        cls.corpus = Corpus.objects.create(title="Deals", creator=cls.owner)
        cls.document, *_ = cls.corpus.add_document(
            document=Document.objects.create(title="Lease", creator=cls.owner),
            user=cls.owner,
        )
        for number in range(5):
            group = Group.objects.create(name=f"Team {number}")
            cls.member.groups.add(group)
            verb = ("read", "update", "comment")[number % 3]
            for row in (cls.corpus, cls.document):
                assign_perm(f"{verb}_{row._meta.model_name}", group, row)
        assign_perm("create_corpus", cls.member, cls.corpus)
        assign_perm("read_corpus", cls.member, cls.corpus)

    def fresh(self, row):
        return type(row)._base_manager.get(pk=row.pk)

    def test_direct_and_group_grants_take_one_query(self):
        corpus = self.fresh(self.corpus)
        with self.assertNumQueries(1):
            names = get_users_permissions_for_obj(self.member, corpus)
        self.assertEqual(
            names, {"create_corpus", "read_corpus", "update_corpus", "comment_corpus"}
        )
        with self.assertNumQueries(1):
            names = get_users_permissions_for_obj(
                self.member, corpus, include_group_permissions=False
            )
        self.assertEqual(names, {"create_corpus", "read_corpus"})

    def test_a_check_and_a_list_agree_on_group_grants(self):
        for action, expected in ((P.READ, True), (P.UPDATE, True), (P.DELETE, False)):
            for row in (self.corpus, self.document):
                with self.subTest(action=action, row=row):
                    self.assertIs(
                        self.fresh(row).user_can(self.member, action), expected
                    )
        self.assertIn(self.document, readable_rows(Document, self.member))

    def test_a_lookup_loads_the_row_and_nothing_else(self):
        for row in (self.document, self.corpus):
            Annotation.objects.create(
                document=self.document, corpus=self.corpus, creator=self.owner, page=1
            )
            with CaptureQueriesContext(connection) as captured:
                found = BaseService.get_or_none(type(row), row.pk, self.member)
            self.assertEqual(found, row)
            self.assertEqual(len(captured), 1)
            self.assertNotIn("RECURSIVE", captured[0]["sql"])

    def test_a_locked_row_is_for_whoever_holds_the_lock(self):
        self.assertFalse(is_locked_by_other(self.member, self.corpus))
        self.corpus.user_lock = self.owner
        self.assertTrue(is_locked_by_other(self.member, self.corpus))
        self.assertFalse(is_locked_by_other(self.owner, self.corpus))
        # Some models have no lock.
        self.assertFalse(is_locked_by_other(self.member, Group()))


class TreeWalkTests(TestCase):
    """Corpuses and folders form trees. Only an ordered list has to walk one."""

    WALK = "WITH RECURSIVE"

    owner: ClassVar[User]
    corpus: ClassVar[Corpus]
    top: ClassVar[CorpusFolder]
    other: ClassVar[CorpusFolder]
    leaf: ClassVar[CorpusFolder]

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username="tree-owner")
        cls.corpus = Corpus.objects.create(title="Tree", creator=cls.owner)
        cls.top, cls.other = (
            CorpusFolder.objects.create(name=name, corpus=cls.corpus, creator=cls.owner)
            for name in ("Top", "Other")
        )
        cls.leaf = CorpusFolder.objects.create(
            name="Leaf", corpus=cls.corpus, parent=cls.top, creator=cls.owner
        )

    def paths(self, rows, field="corpus") -> str:
        return str(DocumentPath.objects.filter(**{f"{field}__in": rows}).query)

    def test_a_subquery_leaves_the_walk_out(self):
        rows = Corpus.objects.visible_to_user(self.owner)
        for subquery in (rows, rows.values("pk"), readable_rows(Corpus, self.owner)):
            self.assertNotIn(self.WALK, self.paths(subquery))
        self.assertEqual(list(Corpus.objects.filter(pk__in=rows.none())), [])

    def test_the_list_itself_keeps_its_order(self):
        """Dropping the walk in place would also change the caller's own list."""
        rows = Corpus.objects.visible_to_user(self.owner)
        self.paths(rows)
        without_tree_walk(rows)
        self.assertIn(self.WALK, str(rows.query))
        self.assertEqual(rows.get(pk=self.corpus.pk).tree_depth, 0)

    def test_a_subquery_that_reads_the_tree_keeps_the_walk(self):
        below = CorpusFolder.objects.descendants(self.top, include_self=True)
        self.assertIn(self.WALK, self.paths(below, "folder"))
        self.assertIn(self.WALK, self.paths(below[:1], "folder"))
        self.assertCountEqual(
            CorpusFolder.objects.filter(pk__in=below), [self.top, self.leaf]
        )
        # Depth and order are tree columns too.
        roots = CorpusFolder.objects.with_tree_fields().filter(tree_depth=0)
        self.assertCountEqual(
            CorpusFolder.objects.filter(pk__in=roots), [self.top, self.other]
        )


class RequestMemoTests(SimpleTestCase):
    def test_it_lasts_as_long_as_the_request(self):
        request = SimpleNamespace()
        request_memo(request, "a")["key"] = 1
        self.assertEqual(request_memo(request, "a"), {"key": 1})
        self.assertEqual(request_memo(request, "b"), {})
        self.assertEqual(request_memo(SimpleNamespace(), "a"), {})

    def test_it_forgets_at_once_without_a_place_to_keep_it(self):
        for nowhere in (None, object()):
            request_memo(nowhere, "a")["key"] = 1
            self.assertEqual(request_memo(nowhere, "a"), {})

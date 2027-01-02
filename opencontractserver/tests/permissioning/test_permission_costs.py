"""What permission checks cost, and that the cheap forms give the same answers."""

import re
from collections import Counter
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser, Group
from django.db import connection
from django.db.models import Case, Value, When
from django.db.models.sql.compiler import SQLCompiler
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from walls.shortcuts import assign_perm

from opencontractserver.annotations.models import (
    Annotation,
    StructuralAnnotationSet,
)
from opencontractserver.conversations.models import (
    Conversation,
    ConversationTypeChoices,
    ModerationAction,
)
from opencontractserver.conversations.services import ConversationService
from opencontractserver.corpuses.models import Corpus, CorpusFolder
from opencontractserver.corpuses.services import CorpusDocumentService
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.extracts.models import Extract
from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.shared.request_memo import answering, request_memo
from opencontractserver.shared.services.authorization.actions import (
    VERBS,
    components,
)
from opencontractserver.shared.services.authorization.standard import (
    get_users_permissions_for_obj,
    is_locked_by_other,
    rows_by_own_rights,
)
from opencontractserver.shared.services.base import BaseService
from opencontractserver.tests.helpers import execute_as
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id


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

    def test_a_check_and_a_list_agree_on_group_grants(self):
        for action, expected in ((P.READ, True), (P.UPDATE, True), (P.DELETE, False)):
            for row in (self.corpus, self.document):
                with self.subTest(action=action, row=row):
                    self.assertIs(
                        self.fresh(row).user_can(self.member, action), expected
                    )
        self.assertIn(self.document, rows_by_own_rights(Document, self.member))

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

    def test_a_visitor_has_no_rights_on_rows_without_a_creator(self):
        """``None == None`` once made every visitor the creator of every profile."""
        self.owner.is_profile_public = True
        self.owner.save()
        self.corpus.is_public = True
        self.corpus.save()
        self.assertEqual(
            get_users_permissions_for_obj(AnonymousUser(), self.owner), set()
        )
        for viewer in (AnonymousUser(), self.member):
            data = execute_as(
                viewer,
                "{ corpuses { edges { node { creator { slug myPermissions } } } } }",
            )
            shown = [edge["node"]["creator"] for edge in data["corpuses"]["edges"]]
            # The profile is public, so it can be read, and that is all.
            self.assertIn(
                {"slug": self.owner.slug, "myPermissions": ["read_user"]}, shown
            )

    def test_a_locked_row_is_for_whoever_holds_the_lock(self):
        self.assertFalse(is_locked_by_other(self.member, self.corpus))
        self.corpus.user_lock = self.owner
        self.assertTrue(is_locked_by_other(self.member, self.corpus))
        self.assertFalse(is_locked_by_other(self.owner, self.corpus))
        # Some models have no lock.
        self.assertFalse(is_locked_by_other(self.member, Group()))

    def test_a_lock_stops_changes_through_the_api(self):
        """Even the owner waits while someone else holds the lock."""
        Corpus.objects.filter(pk=self.corpus.pk).update(user_lock=self.member)
        Document.objects.filter(pk=self.document.pk).update(user_lock=self.member)
        data = execute_as(
            self.owner,
            """mutation ($id: String!) {
                updateCorpus(id: $id, title: "Renamed") { ok } }""",
            id=to_global_id("CorpusType", self.corpus.pk),
        )
        self.assertFalse(data["updateCorpus"]["ok"])
        self.assertEqual(self.fresh(self.corpus).title, "Deals")
        with self.assertRaisesRegex(AssertionError, "locked by another user"):
            execute_as(
                self.owner,
                "mutation ($id: String!) { deleteDocument(id: $id) { ok } }",
                id=to_global_id("DocumentType", self.document.pk),
            )
        self.assertTrue(Document.objects.filter(pk=self.document.pk).exists())


class SubqueryTests(TestCase):
    """The queries about grants, in the SQL of a list and in a request."""

    user: ClassVar[User]

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="reader")

    def compiled(self, query) -> tuple[str, Counter]:
        """The SQL of ``query()``, and how often each query about grants was compiled
        for it, by the table and the permission that it asks for."""
        times: Counter = Counter()
        as_sql = SQLCompiler.as_sql

        def count(compiler, *args, **kwargs):
            sql, params = as_sql(compiler, *args, **kwargs)
            table = compiler.query.model._meta.db_table if compiler.query.model else ""
            if table.endswith("objectpermission"):
                names = [each for each in params if "_" in str(each)]
                times.update((table, name) for name in names)
            return sql, params

        with patch.object(SQLCompiler, "as_sql", count):
            sql, params = query().query.sql_with_params()
        return sql % params, times

    def test_a_bundle_asks_for_each_action_once(self):
        """Every action takes READ as well. A bundle says so once, and not for each."""
        for model in (Corpus, Document, Extract):
            name = model._meta.model_name
            for bundle in (P.EDIT, P.CRUD, P.ALL):
                with self.subTest(model=name, bundle=bundle):
                    sql = str(rows_by_own_rights(model, self.user, bundle).query)
                    asked = Counter(
                        verb
                        for verb in VERBS.values()
                        for _ in re.findall(rf"\b{verb}_{name}\b", sql)
                    )
                    # By a grant to the user, and by one to a group.
                    wanted = {VERBS[each] for each in components(bundle) | {P.READ}}
                    self.assertEqual(asked, dict.fromkeys(wanted, 2))

    def test_a_request_compiles_each_of_them_once(self):
        """A list of annotations asks for the same grants in several places."""
        with answering(SimpleNamespace()):
            sql, times = self.compiled(
                lambda: BaseService.filter_visible(Annotation, self.user)
            )
            again, more = self.compiled(
                lambda: BaseService.filter_visible(Annotation, self.user)
            )
        self.assertEqual(set(times.values()), {1})
        self.assertIn(
            ("documents_documentuserobjectpermission", "read_document"), times
        )
        self.assertGreater(sql.count("read_document"), 2)
        self.assertEqual((again, more), (sql, Counter()))


class DocumentAnnotationTests(TestCase):
    """``docAnnotations`` finds the same rows whichever arguments come with it."""

    owner: ClassVar[User]
    corpus: ClassVar[Corpus]
    document: ClassVar[Document]
    shared: ClassVar[list[Annotation]]
    own: ClassVar[list[Annotation]]

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username="annotation-owner")
        cls.corpus = Corpus.objects.create(title="Leases", creator=cls.owner)
        structure = StructuralAnnotationSet.objects.create(content_hash="lease")
        cls.document, *_ = cls.corpus.add_document(
            document=Document.objects.create(
                title="Lease", creator=cls.owner, structural_annotation_set=structure
            ),
            user=cls.owner,
        )
        assert cls.document.structural_annotation_set_id
        cls.shared = [
            Annotation.objects.create(
                structural_set=cls.document.structural_annotation_set,
                structural=True,
                creator=cls.owner,
                raw_text=f"Heading {number}",
                page=1,
            )
            for number in range(2)
        ]
        cls.own = [
            Annotation.objects.create(
                document=cls.document,
                corpus=cls.corpus,
                creator=cls.owner,
                raw_text=f"Clause {number}",
                page=1,
            )
            for number in range(4)
        ]

    def ask(self, arguments="", fields="", user=None):
        data = execute_as(
            user or self.owner,
            f"""query ($id: ID!) {{ document(id: $id) {{ docAnnotations{arguments} {{
                pageInfo {{ endCursor }} edges {{ node {{ rawText {fields} }} }}
            }} }} }}""",
            id=to_global_id("DocumentType", self.document.pk),
        )
        found = data["document"]["docAnnotations"]
        texts = [edge["node"]["rawText"] for edge in found["edges"]]
        return texts, found["pageInfo"]["endCursor"]

    def texts(self, rows):
        return [row.raw_text for row in rows]

    def test_shared_structure_stays_when_an_argument_is_added(self):
        for arguments in (
            "(structural: true)",
            "(structural: true, first: 50)",
            '(rawText_Contains: "Heading")',
        ):
            with self.subTest(arguments=arguments):
                self.assertCountEqual(self.ask(arguments)[0], self.texts(self.shared))

    def test_structure_of_another_document_stays_out(self):
        Annotation.objects.create(
            structural_set=StructuralAnnotationSet.objects.create(content_hash="x"),
            structural=True,
            creator=self.owner,
            raw_text="Heading of another document",
            page=1,
        )
        self.assertCountEqual(
            self.ask("(first: 50)")[0], self.texts([*self.shared, *self.own])
        )

    def test_pages_do_not_overlap_or_skip(self):
        everything = self.texts([*self.shared, *self.own])
        by_offset = [
            text
            for offset in range(0, 6, 2)
            for text in self.ask(f"(first: 2, offset: {offset})")[0]
        ]
        self.assertEqual(by_offset, everything)
        by_cursor, cursor = self.ask("(first: 2)")
        while cursor:
            page, cursor = self.ask(f'(first: 2, after: "{cursor}")')
            by_cursor += page
        self.assertEqual(by_cursor, everything)

    def ask_in_a_list(self, arguments):
        """The list has loaded the annotations already and filters them in Python."""
        data = execute_as(
            self.owner,
            f"""{{ documents {{ edges {{ node {{ id
                docAnnotations{arguments} {{ edges {{ node {{ rawText }} }} }}
            }} }} }} }}""",
        )
        found = {
            edge["node"]["id"]: edge["node"] for edge in data["documents"]["edges"]
        }
        document = found[to_global_id("DocumentType", self.document.pk)]
        return [edge["node"]["rawText"] for edge in document["docAnnotations"]["edges"]]

    def test_a_list_of_documents_gives_the_same_rows(self):
        for arguments in (
            '(rawText_Contains: "Clause")',
            "(first: 50)",
            '(createdWithAnalyzerId: "nonsense")',
        ):
            with self.subTest(arguments=arguments):
                self.assertCountEqual(
                    self.ask_in_a_list(arguments), self.ask(arguments)[0]
                )

    def test_a_malformed_argument_is_refused_in_a_list_too(self):
        for arguments, message in (
            ('(annotationLabelId: "nonsense", first: 50)', "Invalid ID specified"),
            ('(createdByAnalysisIds: "nonsense")', "invalid literal"),
            ('(orderBy: "nonsense")', "Select a valid choice"),
        ):
            for ask in (self.ask, self.ask_in_a_list):
                with self.subTest(arguments=arguments, ask=ask.__name__):
                    with self.assertRaisesRegex(AssertionError, message):
                        ask(arguments)

    def test_more_rows_take_no_more_queries(self):
        def queries(first):
            with CaptureQueriesContext(connection) as captured:
                found, _ = self.ask(
                    f"(first: {first})", "creator { slug } annotationLabel { text }"
                )
            self.assertEqual(len(found), first)
            return len(captured)

        queries(1)  # Fills the caches that outlive a request.
        self.assertEqual(queries(6), queries(2))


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
        for subquery in (
            rows,
            rows.values("pk"),
            rows_by_own_rights(Corpus, self.owner),
        ):
            self.assertNotIn(self.WALK, self.paths(subquery))
        self.assertEqual(list(Corpus.objects.filter(pk__in=rows.none())), [])

    def test_a_link_preview_leaves_the_walk_out(self):
        Corpus.objects.filter(pk=self.corpus.pk).update(is_public=True)
        document, *_ = self.corpus.add_document(
            document=Document.objects.create(title="Lease", creator=self.owner),
            user=self.owner,
        )
        names = {"user": self.owner.slug, "corpus": self.corpus.slug}
        for preview, more in (
            ("ogCorpusMetadata", ""),
            ("ogDocumentInCorpusMetadata", f', documentSlug: "{document.slug}"'),
        ):
            query = (
                "query ($user: String!, $corpus: String!) { found: "
                f"{preview}(userSlug: $user, corpusSlug: $corpus{more}) {{ title }} }}"
            )
            with CaptureQueriesContext(connection) as captured:
                found = execute_as(AnonymousUser(), query, **names)["found"]
            self.assertIsNotNone(found)
            self.assertFalse([q for q in captured if self.WALK in q["sql"]], preview)

    def test_one_document_looks_at_its_own_paths(self):
        """PostgreSQL reads the whole table of paths if that is only said outside."""
        document = Document.objects.create(title="Lease", creator=self.owner)
        with CaptureQueriesContext(connection) as captured:
            self.assertTrue(CorpusDocumentService.can_open(self.owner, document))
        paths = captured[-1]["sql"].partition('FROM "documents_documentpath"')[2]
        self.assertIn(
            f'"document_id" = {document.pk}', paths.partition(' OR "documents_doc')[0]
        )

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
        folders = CorpusFolder.objects.with_tree_fields()
        self.assertIn(self.WALK, self.paths(folders[:1], "folder"))
        self.assertCountEqual(
            CorpusFolder.objects.filter(pk__in=below), [self.top, self.leaf]
        )
        # Depth and order are tree columns too.
        in_case = Case(When(tree_depth=0, then=Value(True)), default=Value(False))
        for roots in (
            folders.filter(tree_depth=0),
            folders.annotate(root=in_case).filter(root=True).values("pk"),
        ):
            self.assertCountEqual(
                CorpusFolder.objects.filter(pk__in=roots), [self.top, self.other]
            )
        # These choose what is walked, and leave no condition on the rows. They
        # change the queryset itself.
        for walked, expected in (
            (folders.all().tree_filter(name="Top"), [self.top]),
            (folders.all().tree_exclude(name="Top"), [self.other]),
        ):
            self.assertCountEqual(CorpusFolder.objects.filter(pk__in=walked), expected)


class ModerationHistoryTests(TestCase):
    def test_it_takes_one_query(self):
        """Its own rule is narrower than the policy, which would look for lost threads."""
        owner = User.objects.create_user(username="owner")
        corpus = Corpus.objects.create(title="Deals", creator=owner)
        thread = Conversation.objects.create(
            title="Thread",
            chat_with_corpus=corpus,
            creator=owner,
            conversation_type=ConversationTypeChoices.THREAD,
        )
        thread.lock(owner)
        done = ModerationAction.objects.all()
        with self.assertNumQueries(1):
            self.assertEqual(
                ConversationService.moderation_history(done, owner).count(), 1
            )


class RequestMemoTests(SimpleTestCase):
    def test_it_lasts_as_long_as_the_request(self):
        request = SimpleNamespace()
        with answering(request):
            request_memo("a")["key"] = 1
            self.assertEqual(request_memo("b"), {})
        with answering(SimpleNamespace()):
            self.assertEqual(request_memo("a"), {})
        with answering(request):
            self.assertEqual(request_memo("a"), {"key": 1})

    def test_it_forgets_at_once_without_a_request(self):
        request_memo("a")["key"] = 1
        self.assertEqual(request_memo("a"), {})

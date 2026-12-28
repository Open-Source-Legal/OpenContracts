"""A page of a connection counts all rows only for whoever asks for ``totalCount``."""

from itertools import product
from typing import Any, ClassVar

from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from config.graphql.core.relay import (
    ConnectionValue,
    resolve_connection_from_iterable,
)
from opencontractserver.annotations.models import Annotation
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.tests.helpers import execute_as, file_in_corpus
from opencontractserver.users.models import User
from opencontractserver.utils.ids import offset_to_cursor, to_global_id

PAGE_INFO = "pageInfo { hasNextPage hasPreviousPage startCursor endCursor }"


class ConnectionCountTests(TestCase):
    NUMBER = 7

    owner: ClassVar[User]
    corpus: ClassVar[Corpus]

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user("count-owner")
        cls.corpus = Corpus.objects.create(title="Leases", creator=cls.owner)
        document = Document.objects.create(title="Lease", creator=cls.owner)
        file_in_corpus(cls.corpus, document)
        for number in range(cls.NUMBER):
            Annotation.objects.create(
                raw_text=f"Clause {number}",
                document=document,
                corpus=cls.corpus,
                creator=cls.owner,
            )

    def ask(self, selection: str, arguments: str = "") -> tuple[Any, list[str]]:
        """The annotations connection, and the counts that it took."""
        query = "query {{ annotations{} {{ {} }} }}".format(
            f"({arguments})" if arguments else "",
            selection,
        )
        cache.clear()  # The count over all corpuses is kept there for a while.
        with CaptureQueriesContext(connection) as queries:
            data = execute_as(self.owner, query)["annotations"]
        return data, [q["sql"] for q in queries if "COUNT(" in q["sql"].upper()]

    def test_only_total_count_counts(self):
        in_corpus = f'corpusId: "{to_global_id("CorpusType", self.corpus.pk)}"'
        for scope in ("", in_corpus):
            edges = "edges { node { rawText } }"
            with self.subTest(scope=bool(scope)):
                first = ", ".join(filter(None, [scope, "first: 3"]))
                page, counts = self.ask(f"{edges} {PAGE_INFO}", first)
                self.assertEqual(counts, [])
                self.assertEqual(len(page["edges"]), 3)
                self.assertTrue(page["pageInfo"]["hasNextPage"])

                page, counts = self.ask(f"totalCount {edges} {PAGE_INFO}", first)
                self.assertEqual(len(counts), 1)
                self.assertEqual(page["totalCount"], self.NUMBER)
                self.assertEqual(len(page["edges"]), 3)

                page, counts = self.ask("totalCount", scope)
                self.assertEqual((page["totalCount"], len(counts)), (self.NUMBER, 1))

    def test_following_the_cursors_visits_every_row_once(self):
        seen: list[str] = []
        arguments, more = "first: 3", True
        while more:
            page, counts = self.ask(f"edges {{ node {{ id }} }} {PAGE_INFO}", arguments)
            self.assertEqual(counts, [])
            seen += [edge["node"]["id"] for edge in page["edges"]]
            more = page["pageInfo"]["hasNextPage"]
            arguments = f'first: 3, after: "{page["pageInfo"]["endCursor"]}"'
        self.assertEqual(len(seen), self.NUMBER)
        self.assertEqual(len(set(seen)), self.NUMBER)

    def test_every_page_is_that_of_a_list(self):
        """A list knows its length, so it takes the way that counts."""
        rows = Annotation.objects.order_by("pk")
        listed = list(rows.all())  # ``rows`` stays a query.

        def shown(value: ConnectionValue):
            info = value.page_info
            return (
                [(edge.node.pk, edge.cursor) for edge in value.edges],
                (info.has_next_page, info.has_previous_page),
                (info.start_cursor, info.end_cursor),
                value.length,
            )

        sizes = (None, 0, 1, 3, self.NUMBER, self.NUMBER + 1)
        positions = (None, 0, 2, self.NUMBER - 1, self.NUMBER, self.NUMBER + 5)
        cursors = [
            position if position is None else offset_to_cursor(position)
            for position in positions
        ]
        for first, last, after, before, offset, limit in product(
            sizes, (None, 2), [*cursors, "nonsense"], cursors, (None, 2), (None, 5)
        ):
            args = {
                "first": first,
                "last": last,
                "after": after,
                "before": before,
                "offset": offset,
            }
            args = {name: value for name, value in args.items() if value is not None}
            with self.subTest(limit=limit, **args):
                try:
                    expected = shown(
                        resolve_connection_from_iterable(listed, args, max_limit=limit)
                    )
                except TypeError as unusable:  # An offset after a broken cursor.
                    with self.assertRaises(type(unusable)):
                        resolve_connection_from_iterable(rows, args, max_limit=limit)
                    continue
                found = shown(
                    resolve_connection_from_iterable(rows, args, max_limit=limit)
                )
                self.assertEqual(found, expected)

    def test_the_end_of_the_list_tells_how_long_it_is(self):
        rows = Annotation.objects.order_by("pk")
        for after, size in ((None, self.NUMBER), (self.NUMBER - 2, 3)):
            args: dict[str, Any] = {"first": size}
            if after is not None:
                args["after"] = offset_to_cursor(after)
            value = resolve_connection_from_iterable(rows, args)
            with self.subTest(after=after), self.assertNumQueries(1):
                self.assertTrue(value.edges)
                self.assertEqual(value.length, self.NUMBER)

    def test_nothing_is_fetched_from_beyond_a_known_end(self):
        nothing = Annotation.objects.filter(raw_text="absent")
        everything = Annotation.objects.order_by("pk")
        beyond = {"after": offset_to_cursor(self.NUMBER)}
        for rows, args, length in (
            (nothing, {}, 0),
            (everything, beyond, self.NUMBER),
        ):
            value = resolve_connection_from_iterable(rows, args)
            with self.subTest(length=length), self.assertNumQueries(1):
                self.assertEqual(value.length, length)
                self.assertEqual(value.edges, [])
                self.assertFalse(value.page_info.has_next_page)

    def test_an_old_count_hides_no_rows(self):
        cache.clear()
        rows = Annotation.objects.filter(raw_text="new").with_cached_count()
        self.assertEqual(resolve_connection_from_iterable(rows, {}).length, 0)
        first = Annotation.objects.first()
        Annotation.objects.filter(pk=first.pk).update(raw_text="new")
        value = resolve_connection_from_iterable(rows, {})
        self.assertEqual(value.length, 0)
        self.assertEqual([edge.node for edge in value.edges], [first])
        self.assertEqual(value.length, 0)  # Two answers in one response are the same.

    def test_a_count_that_the_caller_knows_is_used(self):
        rows = Annotation.objects.order_by("pk")
        value = resolve_connection_from_iterable(
            rows, {"first": 2}, count=lambda: self.NUMBER
        )
        with self.assertNumQueries(1):
            self.assertEqual(len(value.edges), 2)
            self.assertTrue(value.page_info.has_next_page)
            self.assertEqual(value.length, self.NUMBER)

    def test_positions_that_are_none(self):
        """Any number can be asked for. None of them may break the rest of a request."""
        arguments = [f'after: "{offset_to_cursor(n)}"' for n in (2**63 - 1, 10**30)]
        for argument in arguments:
            query = "query { annotations(%s) { edges { cursor } } me { slug } }"
            with self.subTest(argument):
                data = execute_as(self.owner, query % argument)
                self.assertEqual(data["annotations"], {"edges": []})
                self.assertEqual(data["me"]["slug"], self.owner.slug)
        rows = Annotation.objects.order_by("pk")
        for args in ({"offset": -1}, {"after": offset_to_cursor(-3)}):
            with self.subTest(args), self.assertRaisesMessage(ValueError, "Negative"):
                resolve_connection_from_iterable(rows, args)

    def test_negative_sizes_are_refused(self):
        for name in ("first", "last"):
            both: tuple[Any, ...] = (Annotation.objects.all(), [])
            for rows in both:
                with self.assertRaisesMessage(ValueError, "non-negative"):
                    resolve_connection_from_iterable(rows, {name: -1})

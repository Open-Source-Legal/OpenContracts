"""Fields of a list are answered for all its rows at once, and each row gets its own answer."""

from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.conf import settings
from django.contrib.auth.models import Group
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from walls import barriers
from walls.shortcuts import assign_perm

from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import (
    Annotation,
    AnnotationLabel,
    StructuralAnnotationSet,
)
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
    MessageTypeChoices,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.mcp import server
from opencontractserver.shared.request_memo import current_scope
from opencontractserver.shared.services.authorization import policies
from opencontractserver.tests.helpers import execute_as
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)


def gid(row) -> str:
    return to_global_id(f"{type(row).__name__}Type", row.pk)


class PageCase(TestCase):
    owner: ClassVar[Any]
    corpus: ClassVar[Corpus]
    documents: ClassVar[list[Document]]
    shared: ClassVar[StructuralAnnotationSet]
    heading: ClassVar[Annotation]

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user("page-owner")
        cls.corpus = Corpus.objects.create(title="Matter", creator=cls.owner)
        # Two copies of one file share their parser output.
        cls.shared = StructuralAnnotationSet.objects.create(content_hash="page")
        cls.documents = [
            cls.corpus.add_document(
                document=Document.objects.create(
                    title=title,
                    creator=cls.owner,
                    structural_annotation_set=cls.shared,
                ),
                user=cls.owner,
            )[0]
            for title in ("First", "Second")
        ]
        sets = {document.structural_annotation_set_id for document in cls.documents}
        assert len(sets) == 1
        cls.heading = Annotation.objects.create(
            structural_set_id=sets.pop(),
            structural=True,
            raw_text="Heading",
            page=0,
            creator=cls.owner,
        )

    def ask(self, query, user=None, **variables):
        """The answer, and how many queries it took."""
        with CaptureQueriesContext(connection) as captured:
            data = execute_as(user or self.owner, query, **variables)
        return data, len(captured)

    def assert_flat(self, add, rows, query, **variables):
        """More rows take no more queries."""
        add(2)
        self.ask(query, **variables)  # Fills what outlives a request.
        few, before = self.ask(query, **variables)
        add(6)
        many, after = self.ask(query, **variables)
        self.assertEqual(len(rows(many)) - len(rows(few)), 6)
        self.assertEqual(after, before)
        return rows(many)


class AnnotationPageTests(PageCase):
    def analyses(self):
        analyzer = Analyzer.objects.create(
            id="page", description="x", task_name="t", creator=self.owner
        )
        return [
            Analysis.objects.create(
                analyzer=analyzer, analyzed_corpus=self.corpus, creator=self.owner
            )
            for _ in range(2)
        ]

    def test_the_analysis_of_each_annotation(self):
        analyses = self.analyses()
        document = self.documents[0]

        def add(count):
            for number in range(count):
                Annotation.objects.create(
                    document=document,
                    corpus=self.corpus,
                    creator=self.owner,
                    raw_text=str(analyses[number % 2].pk),
                    analysis=analyses[number % 2],
                    page=0,
                )

        edges = self.assert_flat(
            add,
            lambda data: data["annotations"]["edges"],
            """query ($corpus: ID) { annotations(
                corpusId: $corpus, structural: false, first: 100
            ) { edges { node { rawText analysis { id } } } } }""",
            corpus=gid(self.corpus),
        )
        for edge in edges:
            made_by = to_global_id("AnalysisType", edge["node"]["rawText"])
            self.assertEqual(edge["node"]["analysis"], {"id": made_by})

        def add_to_first(count):
            for _ in range(count):
                Annotation.objects.create(
                    document=document,
                    corpus=self.corpus,
                    creator=self.owner,
                    raw_text="Rent",
                    analysis=analyses[0],
                    page=0,
                )

        rows = self.assert_flat(
            add_to_first,
            lambda data: data["document"]["allAnnotations"],
            """query ($document: ID!, $corpus: ID!, $analysis: ID) {
                document(id: $document) { allAnnotations(
                    corpusId: $corpus, analysisId: $analysis
                ) { analysis { id } } }
            }""",
            document=gid(document),
            corpus=gid(self.corpus),
            analysis=gid(analyses[0]),
        )
        self.assertEqual({row["analysis"]["id"] for row in rows}, {gid(analyses[0])})

    def test_a_private_analysis_stays_out(self):
        """The rows of a page share the lookup, and not the answer of another viewer."""
        mine, other = self.analyses()
        reader = User.objects.create_user("page-reader")
        grant(reader, self.corpus, [P.READ])
        grant(reader, mine, [P.READ])
        for analysis in (mine, other):
            Annotation.objects.create(
                document=self.documents[0],
                corpus=self.corpus,
                creator=self.owner,
                raw_text=str(analysis.pk),
                analysis=analysis,
                page=0,
            )
        data, _ = self.ask(
            """query ($corpus: ID) { annotations(
                corpusId: $corpus, structural: false
            ) { edges { node { rawText analysis { id } } } } }""",
            user=reader,
            corpus=gid(self.corpus),
        )
        shown = {
            edge["node"]["rawText"]: edge["node"]["analysis"]
            for edge in data["annotations"]["edges"]
        }
        self.assertEqual(shown, {str(mine.pk): {"id": gid(mine)}, str(other.pk): None})


class SchemaPageTests(PageCase):
    """Each extract has a schema of its own."""

    QUERY = """query { extracts { edges { node { fieldset {
        columnCount fullColumnList { name }
    } } } } }"""

    def add(self, count):
        for _ in range(count):
            schema = Fieldset.objects.create(name="Terms", creator=self.owner)
            for name in ("Rent", "Term"):
                Column.objects.create(
                    name=name, fieldset=schema, output_type="str", creator=self.owner
                )
            Extract.objects.create(
                name="Terms", corpus=self.corpus, fieldset=schema, creator=self.owner
            )

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_the_count_by_itself(self):
        """It does not load the columns, and leaves out the same ones."""
        self.add(1)
        schema = Fieldset.objects.get()

        def count():
            query = "query ($id: ID!) { fieldset(id: $id) { columnCount } }"
            return self.ask(query, id=gid(schema))[0]["fieldset"]["columnCount"]

        self.assertEqual(count(), 2)
        hidden = Column.objects.get(name="Rent")
        barriers.screen("Not theirs", [self.owner], [hidden])
        self.assertEqual(count(), 1)

    def test_two_extracts_of_one_schema(self):
        self.add(1)
        extract = Extract.objects.get()
        extract.pk = None
        extract.save()
        data, _ = self.ask(self.QUERY)
        shown = [edge["node"]["fieldset"] for edge in data["extracts"]["edges"]]
        self.assertEqual([each["columnCount"] for each in shown], [2, 2])
        self.assertEqual([len(each["fullColumnList"]) for each in shown], [2, 2])

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_the_columns_of_many_schemas(self):
        self.add(1)
        hidden = Column.objects.get(name="Rent")
        barriers.screen("Not theirs", [self.owner], [hidden])
        extracts = self.assert_flat(
            self.add,
            lambda data: [edge["node"] for edge in data["extracts"]["edges"]],
            self.QUERY,
        )
        shown = [extract["fieldset"] for extract in extracts]
        for fieldset in shown:
            self.assertEqual(fieldset["columnCount"], len(fieldset["fullColumnList"]))
        self.assertEqual(sorted({each["columnCount"] for each in shown}), [1, 2])


class CellPageTests(PageCase):
    QUERY = """query ($extract: ID!) { extract(id: $extract) { fullDatacellList {
        id document { title } fullSourceList { rawText document { title } }
    } } }"""

    def setUp(self):
        self.schema = Fieldset.objects.create(name="Terms", creator=self.owner)
        self.extract = Extract.objects.create(
            name="Terms", corpus=self.corpus, fieldset=self.schema, creator=self.owner
        )
        self.extract.documents.add(*self.documents)

    def add(self, count):
        """One column for each, with a cell for both documents."""
        for number in range(count // 2):
            column = Column.objects.create(
                name=f"Term {number}",
                fieldset=self.schema,
                output_type="str",
                creator=self.owner,
            )
            for document in self.documents:
                cell = Datacell.objects.create(
                    extract=self.extract,
                    column=column,
                    document=document,
                    data={},
                    data_definition="str",
                    creator=self.owner,
                )
                clause = Annotation.objects.create(
                    document=document,
                    corpus=self.corpus,
                    creator=self.owner,
                    raw_text=f"Clause of {document.title}",
                    page=0,
                )
                cell.sources.add(clause, self.heading)

    def test_each_cell_has_its_own_sources(self):
        """Both documents cite the same heading, and each cell opens its own copy."""
        cells = self.assert_flat(
            self.add,
            lambda data: data["extract"]["fullDatacellList"],
            self.QUERY,
            extract=gid(self.extract),
        )
        for cell in cells:
            document = cell["document"]
            self.assertCountEqual(
                cell["fullSourceList"],
                [
                    {"rawText": "Heading", "document": document},
                    {"rawText": f"Clause of {document['title']}", "document": document},
                ],
            )

    def test_flags_of_cells_and_of_what_they_quote(self):
        """What an extract quotes asks about the extract. That is one question."""
        query = """query ($extract: ID!) { extract(id: $extract) { fullDatacellList {
            id myPermissions fullSourceList { id myPermissions }
        } } }"""

        def add(count):
            self.add(count)
            Annotation.objects.filter(structural=False).update(
                created_by_extract=self.extract
            )

        cells = self.assert_flat(
            add,
            lambda data: data["extract"]["fullDatacellList"],
            query,
            extract=gid(self.extract),
        )
        for cell in cells:
            self.assertIn("update_datacell", cell["myPermissions"])
            quoted = {tuple(row["myPermissions"]) for row in cell["fullSourceList"]}
            self.assertTrue(any("update_annotation" in each for each in quoted))

    def test_many_documents(self):
        """Each has parser output of its own, as the documents of most extracts do."""
        column = Column.objects.create(
            name="Term", fieldset=self.schema, output_type="str", creator=self.owner
        )

        def add(count):
            for _ in range(count):
                title = f"Lease {self.extract.documents.count()}"
                parsed = StructuralAnnotationSet.objects.create(content_hash=title)
                document, *_ = self.corpus.add_document(
                    document=Document.objects.create(
                        title=title,
                        creator=self.owner,
                        structural_annotation_set=parsed,
                    ),
                    user=self.owner,
                )
                self.extract.documents.add(document)
                heading = Annotation.objects.create(
                    structural_set_id=document.structural_annotation_set_id,
                    structural=True,
                    raw_text=title,
                    page=0,
                    creator=self.owner,
                )
                Datacell.objects.create(
                    extract=self.extract,
                    column=column,
                    document=document,
                    data={},
                    data_definition="str",
                    creator=self.owner,
                ).sources.add(heading)

        cells = self.assert_flat(
            add,
            lambda data: data["extract"]["fullDatacellList"],
            self.QUERY,
            extract=gid(self.extract),
        )
        for cell in cells:
            document = cell["document"]
            self.assertEqual(
                cell["fullSourceList"],
                [{"rawText": document["title"], "document": document}],
            )

    def test_a_source_opens_in_the_corpus_of_its_extract(self):
        """Also if one list has extracts of two corpuses about the same document."""
        other = Corpus.objects.create(title="Other", creator=self.owner)
        second = Extract.objects.create(
            name="Second", corpus=other, fieldset=self.schema, creator=self.owner
        )
        column = Column.objects.create(
            name="Term", fieldset=self.schema, output_type="str", creator=self.owner
        )
        for extract in (self.extract, second):
            Datacell.objects.create(
                extract=extract,
                column=column,
                document=self.documents[0],
                data={},
                data_definition="str",
                creator=self.owner,
            ).sources.add(self.heading)
        data, _ = self.ask("""{ datacells { edges { node {
                extract { corpus { id } } fullSourceList { corpus { id } }
            } } } }""")
        edges = data["datacells"]["edges"]
        self.assertEqual(len(edges), 2)
        for edge in edges:
            corpus = edge["node"]["extract"]["corpus"]
            self.assertEqual(edge["node"]["fullSourceList"], [{"corpus": corpus}])

    def test_schemas_in_use(self):
        def add(count):
            for number in range(count):
                schema = Fieldset.objects.create(
                    name=f"Schema {number}", creator=self.owner
                )
                if number % 2:
                    Extract.objects.create(
                        name=schema.name,
                        corpus=self.corpus,
                        fieldset=schema,
                        creator=self.owner,
                        started="2026-01-01T00:00:00Z",
                    )

        edges = self.assert_flat(
            add,
            lambda data: data["fieldsets"]["edges"],
            "{ fieldsets(first: 100) { edges { node { name inUse } } } }",
        )
        for edge in edges:
            number = edge["node"]["name"].removeprefix("Schema ")
            used = number.isdecimal() and int(number) % 2 == 1
            self.assertEqual(edge["node"]["inUse"], used)


class MessagePageTests(PageCase):
    def test_the_author_of_each_message(self):
        thread = Conversation.objects.create(
            title="Rent",
            chat_with_corpus=self.corpus,
            conversation_type=ConversationTypeChoices.THREAD,
            creator=self.owner,
        )

        def add(count):
            for _ in range(count):
                name = f"author{User.objects.count()}"
                ChatMessage.objects.create(
                    conversation=thread,
                    creator=User.objects.create_user(name, slug=name),
                    content=name,
                    msg_type=MessageTypeChoices.HUMAN,
                )

        rows = self.assert_flat(
            add,
            lambda data: data["chatMessages"],
            """query ($thread: ID!) {
                chatMessages(conversationId: $thread) { content creator { slug } }
            }""",
            thread=gid(thread),
        )
        for row in rows:
            self.assertEqual(row["content"], row["creator"]["slug"])


class SharingPageTests(PageCase):
    def test_who_a_corpus_is_shared_with_and_whether_it_is_published(self):
        everyone, _ = Group.objects.get_or_create(
            name=settings.DEFAULT_PERMISSIONS_GROUP
        )
        reader = User.objects.create_user("page-reader", slug="page-reader")

        def add(count):
            for number in range(count):
                corpus = Corpus.objects.create(
                    title=f"Matter {number}", creator=self.owner
                )
                if number % 2:
                    grant(reader, corpus, [P.READ, P.UPDATE])
                else:
                    assign_perm("read_corpus", everyone, corpus)

        query = """{ corpuses(first: 100) { edges { node {
            title isPublished objectSharedWith
        } } } }"""
        edges = self.assert_flat(add, lambda data: data["corpuses"]["edges"], query)
        for node in (edge["node"] for edge in edges):
            if not node["title"].startswith("Matter "):
                continue
            shared = int(node["title"].removeprefix("Matter ")) % 2 == 1
            self.assertEqual(node["isPublished"], not shared)
            people = [
                (entry["slug"], sorted(entry["permissions"]))
                for entry in node["objectSharedWith"]
                if entry["id"] == reader.pk
            ]
            granted = [("page-reader", ["read_corpus", "update_corpus"])]
            self.assertEqual(people, granted if shared else [])
        # Whoever may not share a corpus does not learn who else has it.
        data, _ = self.ask(query, user=reader)
        for edge in data["corpuses"]["edges"]:
            if edge["node"]["title"].startswith("Matter "):
                self.assertEqual(edge["node"]["objectSharedWith"], [])

    def test_a_model_without_grants_is_never_published(self):
        label = AnnotationLabel.objects.create(text="Risk", creator=self.owner)
        self.assertEqual(policies.published([label]), set())
        self.assertEqual(policies.published([]), set())


class McpCallTests(TestCase):
    """One MCP call remembers what access checks look up, as an HTTP request does."""

    def test_the_memo_lasts_for_one_call(self):
        scopes = []

        def tool(user=None):
            scopes.append(current_scope())
            return {}

        handlers = {"probe": tool}
        with (
            patch.object(server, "TOOL_HANDLERS", handlers),
            patch.object(server, "_check_per_tool_rate_limit", AsyncMock()),
        ):
            for _ in range(2):
                async_to_sync(server.call_tool_handler)("probe", {})
        first, second = scopes
        self.assertIsInstance(first, SimpleNamespace)
        self.assertIsNot(first, second)
        self.assertIsNone(current_scope())

"""One answer about what somebody may do with a row, however it was listed or asked."""

from copy import copy
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser
from django.db import connection, connections, transaction
from django.db.models import BooleanField, Count, ExpressionWrapper, Q
from django.db.models.sql import Query
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from graphql import (
    GraphQLField,
    GraphQLList,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLString,
)
from walls import barriers

from config.graphql.annotation_types import (
    _resolve_AnnotationLabelType_my_permissions as label_permissions,
)
from config.graphql.core.pages import is_listed, list_as_pages, listed_with
from config.graphql.core.permissions import resolve_my_permissions
from opencontractserver.agents.models import AgentConfiguration
from opencontractserver.analyzer.models import Analysis
from opencontractserver.annotations.models import (
    Annotation,
    AnnotationLabel,
    Note,
    Relationship,
    StructuralAnnotationSet,
)
from opencontractserver.annotations.services import (
    AnnotationService,
    RelationshipService,
)
from opencontractserver.badges.models import Badge
from opencontractserver.conversations.models import Conversation
from opencontractserver.corpuses.models import (
    Corpus,
    CorpusAction,
    CorpusActionTrigger,
    CorpusFolder,
)
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.extracts.models import Column, Extract, Fieldset
from opencontractserver.shared.db_utils import CompiledOnce
from opencontractserver.shared.request_memo import answering, deciding
from opencontractserver.shared.services.authorization.actions import VERBS
from opencontractserver.shared.services.authorization.checked import (
    Person,
    checked,
    is_checked,
    readable_by,
)
from opencontractserver.shared.services.authorization.policies import POLICIES, can
from opencontractserver.shared.services.authorization.standard import grant_ids
from opencontractserver.shared.services.base import BaseService
from opencontractserver.tests.helpers import answer_as, execute_as, shown_rights
from opencontractserver.tests.permissioning.test_policies import PolicyCase
from opencontractserver.tests.permissioning.test_row_walls import permission
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user


class OneAnswerTests(PolicyCase):
    def assert_every_way_to_ask_agrees(self, *actions: P):
        """A query, a page of rows and a single row, for every model and action."""
        for label in POLICIES:
            rows = [each[label] for each in (self.rows, self.former_rows)]
            model = type(rows[0])
            stored = model._default_manager.filter(pk__in=[row.pk for row in rows])
            for name in ("owner", "colleague", "former", "superuser", "visitor"):
                user = self.users()[name]
                with deciding():  # One by one, and nothing of it is left for the others.
                    expected = {
                        action: {
                            row.pk for row in stored.all() if can(user, row, action)
                        }
                        for action in VERBS
                    }
                held = BaseService.rights(stored, user)
                for action in actions:
                    pks = expected[action]
                    with self.subTest(model=label, user=name, action=action):
                        with deciding():
                            listed = BaseService.allowed(stored, user, action)
                            self.assertEqual({row.pk for row in listed}, pks)
                        self.assertEqual(
                            {pk for pk, may in held.items() if action in may}, pks
                        )

    def test_for_people_with_grants(self):
        everything: list[Any] = [self.corpus, *self.documents]
        for row in everything:
            set_permissions_for_obj_to_user(self.colleague, row, [P.READ, P.UPDATE])
            set_permissions_for_obj_to_user(self.former, row, [P.CRUD])
        self.assert_every_way_to_ask_agrees(*VERBS)

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_behind_walls(self):
        set_permissions_for_obj_to_user(self.colleague, self.corpus, [P.CRUD])
        barriers.hold(
            "Hold",
            objects=[self.documents[0], self.rows["annotations.labelset"]],
            permissions=["documents.update_document", "annotations.update_labelset"],
        )
        barriers.screen(
            "Folder", parties=[self.owner], objects=[self.rows["corpuses.corpusfolder"]]
        )
        self.assert_every_way_to_ask_agrees(P.READ, P.UPDATE)

    def test_a_link_takes_the_right_to_all_three_parents(self):
        link = self.rows["documents.documentrelationship"]
        parents = [link.corpus, link.source_document, link.target_document]
        links = type(link).objects.filter(pk=link.pk)
        for lacking in (None, *parents):
            with self.subTest(lacking=lacking), transaction.atomic():
                for parent in parents:
                    update = [] if parent == lacking else [P.UPDATE]
                    set_permissions_for_obj_to_user(
                        self.colleague, parent, [P.READ, *update]
                    )
                allowed = BaseService.allowed(links, self.colleague, P.UPDATE)
                self.assertEqual(allowed.exists(), lacking is None)
                self.assertEqual(
                    can(self.colleague, links.get(), P.UPDATE), lacking is None
                )
                transaction.set_rollback(True)

    def test_a_label_set_folder_and_link_take_one_query(self):
        for label in (
            "annotations.labelset",
            "corpuses.corpusfolder",
            "documents.documentrelationship",
        ):
            model = type(self.rows[label])
            with self.subTest(label), CaptureQueriesContext(connection) as queries:
                rows = BaseService.allowed(model.objects.all(), self.owner, P.UPDATE)
                self.assertIn(self.rows[label], list(rows))
            self.assertEqual(len(queries), 1)


class MixedPageTests(PolicyCase):
    """Annotations and relationships of every origin on one page. Each gets its own answer."""

    parsed: ClassVar[list[Document]]

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        elsewhere = Corpus.objects.create(title="Elsewhere", creator=cls.owner)
        first, second = cls.documents
        third = Document.objects.create(title="Third", creator=cls.owner)
        DocumentPath.objects.create(
            document=third,
            corpus=elsewhere,
            creator=cls.owner,
            path="/third",
            version_number=1,
            is_current=True,
            is_deleted=False,
        )

        def share(row, *actions):
            set_permissions_for_obj_to_user(cls.colleague, row, [P.READ, *actions])
            return row

        share(cls.corpus, P.UPDATE)
        share(elsewhere, P.CRUD)
        share(first, P.CRUD)
        share(second, P.COMMENT)
        share(third, P.CRUD)
        made = {"creator": cls.owner}
        analyzer = cls.rows["analyzer.analyzer"]
        schema = cls.rows["extracts.fieldset"]
        sources: list[dict[str, Any]] = [{}]
        for actions in ([], [P.UPDATE]):
            analysis = Analysis.objects.create(
                analyzer=analyzer, analyzed_corpus=cls.corpus, **made
            )
            extract = Extract.objects.create(
                name="Run", corpus=cls.corpus, fieldset=schema, **made
            )
            sources.append({"created_by_analysis": share(analysis, *actions)})
            sources.append({"created_by_extract": share(extract, *actions)})
        kinds = [
            {"creator": creator, "document": document, "corpus": corpus, **source}
            for creator in (cls.owner, cls.colleague)
            for document, corpus in (
                (first, cls.corpus),
                (first, None),
                (second, cls.corpus),
                (third, elsewhere),
            )
            for source in sources
        ]
        kinds.append({"document": first, "structural": True, **made})
        # The parser output of two more documents. Superusers correct it.
        cls.parsed = []
        for name in ("one", "two"):
            layout = StructuralAnnotationSet.objects.create(content_hash=name, **made)
            document = Document.objects.create(
                title=name, structural_annotation_set=layout, is_public=True, **made
            )
            cls.parsed.append(document)
            kinds.append({"structural_set": layout, "structural": True, **made})
        for model in (Annotation, Relationship):
            for kind in kinds:
                model.objects.create(**kind)

    def assert_each_gets_its_own_answer(self):
        found: set[frozenset[P]] = set()
        for model in (Annotation, Relationship):
            for user in (self.owner, self.colleague, self.superuser):
                with deciding():
                    expected = {
                        row.pk: frozenset(
                            each for each in VERBS if can(user, row, each)
                        )
                        for row in model.objects.all()
                    }
                found.update(expected.values())
                for order in ("pk", "-pk"):  # Each kind comes before the others once.
                    with self.subTest(model=model, user=str(user), order=order):
                        page = model.objects.order_by(order)
                        self.assertEqual(BaseService.rights(page, user), expected)
        return found

    def test_each_row_gets_its_own_answer(self):
        self.assertGreater(len(self.assert_each_gets_its_own_answer()), 4)

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_hold_on_one_document_leaves_the_others(self):
        barriers.hold("Kept", [self.parsed[0]], ["documents.update_document"])
        self.assert_each_gets_its_own_answer()


class SpecialRowsTests(PolicyCase):
    """Rows for which a rule has a case of its own. A query and a check say the same."""

    rows_of_note: ClassVar[dict[str, Any]]

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        mine = {"creator": cls.owner}
        schema = Fieldset.objects.create(name="Schema", is_public=True, **mine)
        fields = Fieldset.objects.create(name="Fields", corpus=cls.corpus, **mine)
        column = {"name": "Price", "output_type": "str"}
        field = {**column, "data_type": "STRING", "is_manual_entry": True}
        # Its author reads it by the public flag, without the corpus.
        lost = Conversation.objects.create(
            title="Lost",
            is_public=True,
            chat_with_corpus=cls.corpus,
            conversation_type="thread",
            creator=cls.former,
        )
        everywhere = {
            "name": "Everywhere",
            "corpus": cls.corpus,
            "fieldset": schema,
            "trigger": CorpusActionTrigger.ADD_DOCUMENT,
            "run_on_all_corpuses": True,
        }
        cls.rows_of_note = {
            "global agent": AgentConfiguration.objects.create(
                name="Global", system_instructions="x", scope="GLOBAL", **mine
            ),
            "global badge": Badge.objects.create(
                name="Global", description="x", icon="Star", is_public=True, **mine
            ),
            "column by another": Column.objects.create(
                fieldset=schema, creator=cls.colleague, **column
            ),
            "column by the same": Column.objects.create(
                fieldset=schema, **mine, **column
            ),
            "metadata field": Column.objects.create(
                fieldset=fields, creator=cls.colleague, **field
            ),
            "action everywhere": CorpusAction.objects.create(**everywhere, **mine),
            "thread about a lost matter": lost,
            "note by another": Note.objects.create(
                title="N",
                document=cls.documents[0],
                corpus=cls.corpus,
                creator=cls.former,
            ),
            "note without a corpus": Note.objects.create(
                title="N", document=cls.documents[0], **mine
            ),
            "moderator": cls.rows["conversations.corpusmoderator"],
            "poster": cls.rows["corpuses.artifact"],
        }
        for shared, people in (
            (schema, [cls.colleague, cls.former]),
            (fields, [cls.stranger, cls.former]),
            (cls.corpus, [cls.colleague]),
            (cls.documents[0], [cls.colleague]),
            (cls.rows_of_note["action everywhere"], [cls.colleague]),
            (lost, [cls.former, cls.colleague]),
        ):
            for each in people:
                set_permissions_for_obj_to_user(each, shared, [P.CRUD])

    def answers(self, people, actions) -> dict[str, set[str]]:
        """Who may change each row somehow, after a comparison of the two."""
        found: dict[str, set[str]] = {name: set() for name in self.rows_of_note}
        for name, row in self.rows_of_note.items():
            model = type(row)
            one = model._default_manager.filter(pk=row.pk)
            for who in people:
                user = self.users()[who]
                for action in actions:
                    with self.subTest(row=name, user=who, action=action):
                        checked_one = can(user, one.get(), action)
                        listed = list(BaseService.allowed(one, user, action))
                        self.assertEqual(listed, [row] if checked_one else [])
                        if checked_one and action != P.READ:
                            found[name].add(f"{who} {action.value}")
        return found

    def test_a_query_and_a_check_agree(self):
        found = self.answers(self.users(), (*VERBS, P.EDIT, P.CRUD, P.ALL))
        # The cases that set these rows apart.
        self.assertIn("superuser UPDATE", found["global agent"])
        self.assertIn("superuser UPDATE", found["global badge"])
        for name in ("global agent", "global badge"):
            self.assertNotIn("owner UPDATE", found[name])
        self.assertIn("colleague DELETE", found["column by another"])
        self.assertIn("owner UPDATE", found["column by another"])
        self.assertNotIn("owner DELETE", found["column by another"])
        self.assertIn("owner DELETE", found["metadata field"])
        self.assertFalse(
            {each for each in found["metadata field"] if each.startswith("stranger")}
        )
        self.assertNotIn("colleague DELETE", found["action everywhere"])
        self.assertIn("colleague UPDATE", found["action everywhere"])
        self.assertIn("colleague UPDATE", found["thread about a lost matter"])
        self.assertNotIn("former UPDATE", found["thread about a lost matter"])
        self.assertIn("former UPDATE", found["note by another"])
        self.assertIn("owner UPDATE", found["moderator"])
        self.assertNotIn("colleague UPDATE", found["moderator"])

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_they_agree_under_holds(self):
        """On one right to what the rows belong to, or to the rows themselves."""
        places: list[Any] = [self.corpus, self.documents[0]]
        places += [self.rows_of_note["column by another"].fieldset]
        places += [self.rows_of_note["thread about a lost matter"]]
        for place in places:
            for action in (P.UPDATE, P.DELETE):
                with self.subTest(hold=place, on=action), transaction.atomic():
                    barriers.hold("Hold", [place], [permission(place, action)])
                    self.answers(
                        ("owner", "colleague", "former"), (P.UPDATE, P.DELETE, P.CRUD)
                    )
                    transaction.set_rollback(True)


class ListedRowsTests(PolicyCase):
    def document_lists(self, user, **kwargs):
        place = {"document_id": self.documents[0].pk, "corpus_id": self.corpus.pk}
        return {
            "annotations": AnnotationService.get_document_annotations(
                user=user, **place, **kwargs
            ),
            "annotations of the corpus": AnnotationService.get_corpus_annotations(
                self.corpus.pk, user
            ),
            "relationships": RelationshipService.get_document_relationships(
                user=user, **place
            ),
        }

    def test_a_list_says_that_its_rows_can_be_read(self):
        """Then nobody asks for READ again, and the answers stay the same."""
        for name, user in self.users().items():
            lists = self.document_lists(user)
            del lists["relationships"]  # Their service leaves it to the hook.
            for listed, rows in lists.items():
                with self.subTest(user=name, listed=listed):
                    if rows.exists():
                        self.assertEqual(readable_by(rows), Person.of(user))
                    self.assertEqual(
                        BaseService.rights(rows, user, readable=True),
                        BaseService.rights(rows, user),
                    )

    def test_a_list_without_a_corpus_says_no_such_thing(self):
        Annotation.objects.create(
            document=self.documents[0], structural=True, creator=self.owner
        )
        rows = AnnotationService.get_document_annotations(
            document_id=self.documents[0].pk, user=self.owner
        )
        self.assertTrue(rows.exists())
        self.assertTrue(is_checked(rows, self.owner))
        self.assertIsNone(readable_by(rows))

    def test_an_earlier_version_is_shown_and_not_changed(self):
        DocumentPath.objects.filter(document=self.documents[0]).update(is_current=False)
        Document.objects.filter(pk=self.documents[0].pk).update(is_current=False)
        rows = self.document_lists(self.owner, check_current_version=False)[
            "annotations"
        ]
        self.assertTrue(is_checked(rows, self.owner))
        self.assertIsNone(readable_by(rows))
        shown = shown_rights(rows, self.owner)
        self.assertIn(self.rows["annotations.annotation"].pk, shown)
        for held in shown.values():
            self.assertEqual(held, {P.READ})

    def test_the_mark_is_for_one_person(self):
        rows = checked(Annotation.objects.all(), self.owner)
        narrower = rows.filter(page=1).order_by("-pk").select_related("document")[:5]
        for marked in (rows, narrower):
            self.assertTrue(is_checked(marked, self.owner))
            for other in (self.colleague, AnonymousUser(), None):
                self.assertFalse(is_checked(marked, other))
        others: tuple[Any, ...] = (Annotation.objects.all(), [], None)
        for unmarked in others:
            self.assertFalse(is_checked(unmarked, self.owner))
            self.assertIsNone(readable_by(unmarked))
        for_visitors = checked(Annotation.objects.all(), AnonymousUser())
        self.assertTrue(is_checked(for_visitors, AnonymousUser()))
        self.assertFalse(is_checked(for_visitors, self.owner))

    def test_rows_that_are_added_are_not_marked(self):
        mine = Annotation.objects.filter(creator=self.owner)
        every = Annotation.objects.all()
        rows = checked(mine, self.owner)
        self.assertCountEqual(rows, mine)
        self.assertEqual(rows.count(), mine.count())
        for more in (rows | every, every | rows, rows ^ every, rows.union(every)):
            self.assertFalse(is_checked(more, self.owner))
        self.assertFalse(is_checked((rows | every).filter(page=1), self.owner))
        self.assertCountEqual(rows | every, every)
        self.assertTrue(is_checked(rows & every, self.owner))

    def test_marking_leaves_the_original_alone(self):
        rows = Annotation.objects.all()
        checked(rows, self.owner)
        self.assertFalse(is_checked(rows, self.owner))


class MyPermissionsOfPartsTests(PolicyCase):
    """Rows that follow a parent say what the mutations allow, like all others."""

    def names(self, row, user) -> list[str]:
        info = SimpleNamespace(context=SimpleNamespace(user=user))
        return resolve_my_permissions(row, info)

    def test_a_folder_follows_its_corpus(self):
        folder = self.rows["corpuses.corpusfolder"]
        update = [P.READ, P.UPDATE]
        set_permissions_for_obj_to_user(self.former, self.corpus, update)
        for user, expected in (
            (self.owner, {"create", "read", "remove", "update"}),
            (self.former, {"read", "update"}),
            (self.colleague, {"read"}),
            (self.stranger, set()),
        ):
            with self.subTest(user=str(user)):
                self.assertEqual(
                    self.names(CorpusFolder.objects.get(pk=folder.pk), user),
                    sorted(f"{verb}_corpusfolder" for verb in expected),
                )

    def done(self, user, call: str) -> bool:
        """Whether this mutation goes through. It is undone."""
        with transaction.atomic():
            answer = answer_as(user, f"mutation {{ {call} {{ ok }} }}")
            transaction.set_rollback(True)
        return bool(answer["data"][call.partition("(")[0]]["ok"])

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_label_that_is_kept(self):
        """A hold on either right keeps it from being deleted."""
        label = AnnotationLabel.objects.create(text="Mine", creator=self.colleague)
        gid = to_global_id("AnnotationLabelType", label.pk)
        update = f'updateAnnotationLabel(id: "{gid}", text: "New")'
        remove = f'deleteAnnotationLabel(id: "{gid}")'
        for held, expected in (
            ("update", ["create", "read"]),
            ("remove", ["create", "read", "update"]),
        ):
            with self.subTest(held), transaction.atomic():
                barriers.hold("Kept", [label], [f"annotations.{held}_annotationlabel"])
                fresh = AnnotationLabel.objects.get(pk=label.pk)
                info = SimpleNamespace(context=SimpleNamespace(user=self.colleague))
                self.assertEqual(
                    label_permissions(fresh, info),
                    [f"{verb}_annotationlabel" for verb in expected],
                )
                self.assertEqual(self.done(self.colleague, update), held == "remove")
                self.assertFalse(self.done(self.colleague, remove))
                transaction.set_rollback(True)

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_a_label_behind_a_wall_is_not_read_with_its_set(self):
        """Also where it is shown by itself, and not in the list of the set."""
        label_set = self.rows["annotations.labelset"]
        label = AnnotationLabel.objects.create(text="Theirs", creator=self.owner)
        label_set.annotation_labels.add(label)
        set_permissions_for_obj_to_user(self.colleague, label_set, [P.READ])
        info = SimpleNamespace(context=SimpleNamespace(user=self.colleague))

        def shown():
            return label_permissions(AnnotationLabel.objects.get(pk=label.pk), info)

        self.assertEqual(shown(), ["read_annotationlabel"])
        barriers.screen("Conflict", objects=[label], parties=[self.colleague])
        self.assertEqual(shown(), [])

    def test_the_labels_of_a_set_take_no_query_about_rights(self):
        label_set = self.rows["annotations.labelset"]
        set_permissions_for_obj_to_user(self.colleague, label_set, [P.READ])
        label_set.annotation_labels.add(
            *(
                AnnotationLabel.objects.create(text=str(number), creator=self.owner)
                for number in range(3)
            )
        )
        gid = to_global_id("LabelSetType", label_set.pk)

        def cost(field):
            query = (
                f'{{ labelset(id: "{gid}") {{ allAnnotationLabels {{ {field} }} }} }}'
            )
            with CaptureQueriesContext(connection) as queries:
                found = execute_as(self.colleague, query)["labelset"]
            self.assertEqual(len(found["allAnnotationLabels"]), 3)
            return sum(
                'FROM "annotations_annotationlabel"' in q["sql"] for q in queries
            )

        self.assertEqual((cost("id"), cost("myPermissions")), (1, 1))

    def test_a_label_is_changed_by_its_creator(self):
        """Whoever reads a label set reads its labels. The mutations say the same."""
        label_set = self.rows["annotations.labelset"]
        mine, theirs, built_in = (
            AnnotationLabel.objects.create(text=text, creator=creator, read_only=fixed)
            for text, creator, fixed in (
                ("Mine", self.colleague, False),
                ("Theirs", self.owner, False),
                ("Built in", self.colleague, True),
            )
        )
        label_set.annotation_labels.add(mine, theirs, built_in)
        query = """query ($id: ID!) {
            labelset(id: $id) { allAnnotationLabels { id text myPermissions } } }"""
        gid = to_global_id("LabelSetType", label_set.pk)
        set_permissions_for_obj_to_user(self.colleague, label_set, [P.READ, P.UPDATE])
        set_permissions_for_obj_to_user(self.former, label_set, [P.READ])
        everything = ["create", "read", "remove", "update"]
        for user, expected in (
            (self.colleague, {"Mine": everything}),
            (self.owner, {"Theirs": everything}),
            (self.former, {}),
        ):
            shown = execute_as(user, query, id=gid)["labelset"]["allAnnotationLabels"]
            self.assertEqual(len(shown), 3)
            for label in shown:
                with self.subTest(user=str(user), label=label["text"]):
                    verbs = expected.get(label["text"], ["read"])
                    self.assertEqual(
                        label["myPermissions"],
                        [f"{verb}_annotationlabel" for verb in verbs],
                    )
                    for verb, call in (
                        ("update", 'updateAnnotationLabel(id: "%s", text: "New")'),
                        ("remove", 'deleteAnnotationLabel(id: "%s")'),
                    ):
                        self.assertEqual(
                            self.done(user, call % label["id"]), verb in verbs
                        )

    def test_a_report_is_for_whoever_asked_for_it(self):
        report = self.rows["research.researchreport"]
        query = "query ($id: ID!) { researchReport(id: $id) { myPermissions } }"
        gid = to_global_id("ResearchReportType", report.pk)
        shown = execute_as(self.owner, query, id=gid)["researchReport"]
        self.assertIn("read_researchreport", shown["myPermissions"])
        self.assertEqual(self.names(report, self.stranger), [])

    def test_history_takes_read_on_the_document_itself(self):
        query = "query ($id: ID!, $in: ID!) { document(id: $id, corpusId: $in) { canViewHistory } }"
        place = {
            "id": to_global_id("DocumentType", self.documents[0].pk),
            "in": to_global_id("CorpusType", self.corpus.pk),
        }
        for user, expected in ((self.owner, True), (self.colleague, False)):
            shown = execute_as(user, query, **place)["document"]
            self.assertEqual(shown["canViewHistory"], expected)
        Document.objects.filter(pk=self.documents[0].pk).update(is_public=True)
        shown = execute_as(self.colleague, query, **place)["document"]
        self.assertTrue(shown["canViewHistory"])


class PagesTests(PolicyCase):
    def resolve(self, returned: Any, kind: Any = None) -> Any:
        """What a field gives that returns ``returned``."""
        row = GraphQLObjectType("Row", {"id": GraphQLField(GraphQLString)})
        field = GraphQLField(
            kind or GraphQLNonNull(GraphQLList(row)), resolve=lambda *_: returned
        )
        schema = GraphQLSchema(GraphQLObjectType("Query", {"rows": field}))
        list_as_pages(schema)
        assert schema.query_type is not None
        resolve = schema.query_type.fields["rows"].resolve
        assert resolve is not None
        return resolve(None, None)

    def test_rows_of_a_plain_list_are_a_page(self):
        rows = Document.objects.order_by("pk")
        for returned in (rows, list(rows), tuple(rows)):
            found = self.resolve(returned)
            self.assertEqual(found, list(rows))
            self.assertEqual(listed_with(found[0]), found)

    def test_a_part_of_a_page_stays_in_it(self):
        page = self.resolve(Document.objects.order_by("pk"))
        self.assertEqual(self.resolve(page[:1]), page[:1])
        self.assertEqual(listed_with(page[0]), page)

    def test_everything_else_is_left_alone(self):
        self.assertIsNone(self.resolve(None))
        numbers = iter([1, 2])
        self.assertIs(self.resolve(numbers), numbers)
        row = Document.objects.first()
        names = self.resolve([row], GraphQLList(GraphQLString))
        self.assertFalse(is_listed(names[0]))

    def test_rows_of_a_list_share_their_queries(self):
        """Fields that return a list, and not a connection."""
        place = {"corpus": self.corpus, "creator": self.owner}
        analysis = self.rows["analyzer.analysis"]
        corpus = to_global_id("CorpusType", self.corpus.pk)
        gid = to_global_id("AnalysisType", analysis.pk)
        document = to_global_id("DocumentType", self.documents[0].pk)
        rights = "{ edges { node { myPermissions } } }"
        queries = {
            "allRelationships": f"""{{ document(id: "{document}") {{
                allRelationships(corpusId: "{corpus}") {{
                    sourceAnnotations {rights} targetAnnotations {rights} }} }} }}""",
            "corpusFolders": f'{{ corpusFolders(corpusId: "{corpus}") {{ myPermissions }} }}',
            "fullAnnotationList": f"""{{ analysis(id: "{gid}") {{
                fullAnnotationList {{ myPermissions }} }} }}""",
        }

        analysis.analyzed_documents.add(self.documents[0])

        def cost(query):
            """The number of queries, and of rows that say what the owner may do."""
            for _ in range(2):  # The first one fills caches of the process.
                user = User.objects.get(pk=self.owner.pk)
                with CaptureQueriesContext(connection) as captured:
                    answer = execute_as(user, query)
            return len(captured), str(answer).count("myPermissions")

        def grow(count):
            for number in range(count):
                CorpusFolder.objects.create(name=f"{count}-{number}", **place)
                made_by: tuple[dict[str, Any], ...] = (
                    {},
                    {"created_by_analysis": analysis},
                )
                for source in made_by:
                    end = Annotation.objects.create(
                        document=self.documents[0], **place, **source
                    )
                    link = Relationship.objects.create(
                        document=self.documents[0], **place, **source
                    )
                    link.source_annotations.add(end)
                    link.target_annotations.add(end)
                Annotation.objects.create(
                    analysis=analysis, document=self.documents[0], **place
                )

        grow(1)
        few = {name: cost(query) for name, query in queries.items()}
        grow(6)
        for name, query in queries.items():
            with self.subTest(name):
                asked, rows = cost(query)
                self.assertEqual(asked, few[name][0])
                self.assertGreaterEqual(rows, few[name][1] + 6)


class CompiledOnceTests(PolicyCase):
    def test_it_finds_what_the_query_finds(self):
        set_permissions_for_obj_to_user(self.colleague, self.documents[1], [P.READ])
        mine = Document.objects.filter(creator=self.owner).values("pk")
        shared = CompiledOnce(mine)
        every = Relationship.objects.filter(
            Q(document__in=shared) | Q(corpus__isnull=True), document__in=shared
        )
        plain = Relationship.objects.filter(
            Q(document__in=mine) | Q(corpus__isnull=True), document__in=mine
        )
        self.assertTrue(plain.exists())
        self.assertCountEqual(every, plain)
        self.assertCountEqual(
            Document.objects.exclude(pk__in=shared),
            Document.objects.exclude(pk__in=mine),
        )
        nothing = CompiledOnce(Document.objects.none().values("pk"))
        self.assertFalse(Document.objects.filter(pk__in=nothing).exists())
        self.assertTrue(Document.objects.exclude(pk__in=nothing).exists())

    def test_each_database_has_its_own_sql(self):
        shared = CompiledOnce(Document.objects.values("pk"))
        database = connections[connection.alias]
        other = copy(database)
        other.alias = "other"
        with patch.object(
            Query, "get_compiler", autospec=True, side_effect=Query.get_compiler
        ) as compilers:
            for each in (database, other, database, other):
                shared.as_sql(None, each)
        used = [call.kwargs["connection"].alias for call in compilers.call_args_list]
        self.assertEqual(used, [database.alias, "other"])

    def test_it_stays_out_of_a_grouping(self):
        mine = Document.objects.filter(creator=self.owner).values("pk")
        for known in (CompiledOnce(mine), mine):
            counted = Document.objects.annotate(
                mine=ExpressionWrapper(Q(pk__in=known), BooleanField())
            ).annotate(paths=Count("path_records"))
            self.assertEqual(
                {row.pk: (row.mine, row.paths) for row in counted},
                {row.pk: (True, 1) for row in self.documents},
            )
            filed = counted.filter(Q(paths__gt=1) | Q(pk__in=known))
            self.assertCountEqual(filed, self.documents)

    def test_a_request_shares_it_and_sees_new_grants(self):
        document = self.documents[1]
        with answering(SimpleNamespace()):
            first = grant_ids(Document, self.colleague)
            self.assertIs(grant_ids(Document, self.colleague), first)
            self.assertIsNot(grant_ids(Document, self.stranger), first)
            self.assertIsNot(grant_ids(Document, self.colleague, groups=True), first)
            self.assertIsNot(
                grant_ids(Document, self.colleague, action=P.UPDATE), first
            )
            found = Document.objects.filter(pk__in=first)
            self.assertNotIn(document, found.all())
            set_permissions_for_obj_to_user(self.colleague, document, [P.READ])
            self.assertIn(document, found.all())
        self.assertIsNot(grant_ids(Document, self.colleague), first)

    def test_corpuses_are_found_as_before(self):
        personal = Q(is_personal=True)
        listed = BaseService.filter_visible(Corpus, self.member).exclude(personal)
        self.assertEqual(list(listed), [self.corpus])
        self.assertEqual(listed.filter(title="Matter").count(), 1)

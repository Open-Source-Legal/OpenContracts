"""Work for many people or rows takes a fixed number of queries, with the same result."""

from typing import Any, ClassVar
from unittest.mock import patch

from django.contrib.auth.models import Group
from django.db import connection, connections
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from walls import barriers
from walls.shortcuts import assign_perm

from opencontractserver.annotations.models import Annotation
from opencontractserver.conversations.models import (
    Conversation,
    ConversationTypeChoices,
)
from opencontractserver.conversations.services import ConversationService
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import CorpusDocumentService
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.mcp.tools import search_corpus
from opencontractserver.pipeline.utils import get_default_embedder_path
from opencontractserver.tasks.extract_orchestrator_tasks import run_extract
from opencontractserver.tests.embedding_fixtures import fingerprint
from opencontractserver.tests.permissioning.test_private_names import NamesTestCase
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)


def queries(run) -> int:
    with CaptureQueriesContext(connection) as captured:
        run()
    return len(captured)


class ReadersTests(NamesTestCase):
    """``readers`` is the rule of ``conversations`` the other way around."""

    people: ClassVar[dict[str, User]]
    team: ClassVar[Group]

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.team = Group.objects.create(name="Team")
        names = "corpus document both group_corpus group_thread thread nobody off"
        cls.people = {
            "owner": cls.owner,
            "starter": cls.colleague,
            **{name: User.objects.create_user(name) for name in names.split()},
            "root": User.objects.create_superuser("root", password="x"),
        }
        for name in ("corpus", "both", "off"):
            grant(cls.people[name], cls.corpus, [P.READ])
        for name in ("document", "both", "off"):
            grant(cls.people[name], cls.document, [P.READ])
        User.objects.filter(username="off").update(is_active=False)

    def conversations(self):
        """One of each kind: what it is about, whose it is and whom it is shared with."""
        about: tuple[dict[str, Any], ...] = (
            {},
            {"chat_with_corpus": self.corpus},
            {"chat_with_document": self.document},
            {"chat_with_corpus": self.corpus, "chat_with_document": self.document},
        )
        for kind in ConversationTypeChoices.values:
            for matters in about:
                if len(matters) > 1 and kind == ConversationTypeChoices.CHAT:
                    continue  # A chat is about one of them.
                for more in ({}, {"is_public": True}, {"closed_to_creator": True}):
                    row = Conversation.objects.create(
                        title=f"{kind} {matters} {more}",
                        conversation_type=kind,
                        creator=self.colleague,
                        **matters,
                        **more,
                    )
                    grant(self.colleague, row, [P.CRUD])
                    grant(self.people["thread"], row, [P.READ])
                    yield row

    def assert_same(self):
        ids = {user.pk for user in self.people.values()}
        for row in self.conversations():
            with self.subTest(row.title):
                expected = {
                    pk for pk in ids if row.user_can(User.objects.get(pk=pk), P.READ)
                }
                self.assertEqual(ConversationService.filter_readers(row, ids), expected)

    def test_they_are_those_who_can_read_it(self):
        self.assert_same()

    def test_grants_of_a_group_count(self):
        self.team.user_set.add(self.people["group_corpus"], self.colleague)
        assign_perm("read_corpus", self.team, self.corpus)
        self.assert_same()
        thread = Conversation.objects.create(
            title="Shared",
            conversation_type=ConversationTypeChoices.THREAD,
            chat_with_document=self.document,
            creator=self.colleague,
        )
        everyone = {user.pk for user in self.people.values()}
        for shared in (False, True):
            if shared:
                self.team.user_set.add(self.people["group_thread"])
                assign_perm("read_conversation", self.team, thread)
            self.assertEqual(
                ConversationService.filter_readers(thread, everyone),
                {
                    pk
                    for pk in everyone
                    if thread.user_can(User.objects.get(pk=pk), P.READ)
                },
            )

    @override_settings(WALLS_ENFORCE_WALLS=True)
    def test_walls_count(self):
        both = self.people["both"]
        for around in (self.corpus, self.document):
            with self.subTest(around=around):
                wall = barriers.screen("S", [both, self.colleague], [around])
                self.assert_same()
                wall.delete()
                wall = barriers.restrict("R", [both], [around])
                self.assert_same()
                wall.delete()

    def test_more_people_take_no_more_queries(self):
        thread = Conversation.objects.create(
            title="Busy",
            conversation_type=ConversationTypeChoices.THREAD,
            chat_with_corpus=self.corpus,
            creator=self.owner,
        )
        few = {user.pk for user in self.people.values()}
        many = few | {User.objects.create_user(f"reader-{n}").pk for n in range(10)}
        counts = [
            queries(lambda: ConversationService.filter_readers(thread, ids))
            for ids in (few, many)
        ]
        self.assertEqual(counts[0], counts[1])
        thread.soft_delete_thread(self.owner)
        self.assertEqual(ConversationService.filter_readers(thread, many), set())


class ManyDocumentsTests(NamesTestCase):
    def filled(self, count) -> tuple[Corpus, list[int]]:
        corpus = self.make_corpus(f"Corpus of {count}", self.owner)
        rows = [self.file(corpus, f"D{n}", self.owner) for n in range(count)]
        return corpus, [row.pk for row in rows]

    def test_removing_documents(self):
        counts = []
        for size in (2, 8):
            corpus, pks = self.filled(size)
            stranger = Document.objects.create(title="Other", creator=self.owner)
            counts.append(
                queries(
                    lambda: self.assertEqual(
                        CorpusDocumentService.remove_documents_from_corpus(
                            self.owner, [*pks, stranger.pk], corpus
                        ),
                        (size, ""),
                    )
                )
            )
            trashed = DocumentPath.objects.filter(
                corpus=corpus, is_current=True, is_deleted=True
            )
            self.assertEqual(
                set(trashed.values_list("document_id", flat=True)), set(pks)
            )
        self.assertLessEqual(counts[1] - counts[0], 1)

    def test_all_of_them_are_removed_or_none(self):
        """Something goes wrong halfway."""
        corpus, pks = self.filled(3)
        create = DocumentPath.objects.bulk_create

        def fail(*args, **kwargs):
            create(*args, **kwargs)
            raise RuntimeError("Lost the connection")

        with patch.object(type(DocumentPath.objects), "bulk_create", side_effect=fail):
            removed, error = CorpusDocumentService.remove_documents_from_corpus(
                self.owner, pks, corpus
            )
        self.assertEqual(removed, 0)
        self.assertIn("Lost the connection", error)
        live = DocumentPath.objects.live(corpus_id=corpus.pk)
        self.assertEqual(set(live.values_list("document_id", flat=True)), set(pks))

    def test_the_cells_of_an_extract_need_no_grants(self):
        """Whoever ran it made them, and so has every right to them."""
        fieldset = Fieldset.objects.create(name="Terms", creator=self.owner)
        for name in ("Rent", "Term"):
            Column.objects.create(
                name=name,
                fieldset=fieldset,
                output_type="str",
                task_name="no.such.task",
                creator=self.owner,
            )
        extract = Extract.objects.create(
            name="Review", corpus=self.corpus, fieldset=fieldset, creator=self.owner
        )
        extract.documents.add(self.document)
        run_extract(extract.pk, self.owner.pk)
        cells = list(Datacell.objects.filter(extract=extract))
        self.assertEqual(len(cells), 2)
        for cell in cells:
            self.assertFalse(cell.datacelluserobjectpermission_set.exists())
            self.assertTrue(cell.user_can(self.owner, P.CRUD))

    def test_search_over_mcp_orders_by_the_index(self):
        """It starts where every search does, and has each row once."""
        embedder, vector = get_default_embedder_path(), [0.5] * 384
        for text in ("The tenant pays the rent.", "The landlord repairs."):
            Annotation.objects.create(
                document=self.document,
                corpus=self.corpus,
                raw_text=text,
                creator=self.owner,
            ).add_embedding(embedder, vector, configuration=fingerprint(embedder))
        with (
            patch.object(Corpus, "embed_text", return_value=(embedder, vector)),
            CaptureQueriesContext(connection) as captured,
        ):
            found = search_corpus(
                str(self.corpus.slug), "roof", granularity="passage", user=self.owner
            )
        # Neither has the word, so these did not come from the search in the text.
        self.assertEqual(len(found["results"]), 2)
        for passage in found["results"]:
            self.assertAlmostEqual(passage["similarity_score"], 1.0, places=3)
        (nearest,) = (
            query["sql"]
            for query in captured
            if "raw_text" in query["sql"] and "<=>" in query["sql"]
        )
        self.assertNotIn("DISTINCT", nearest)


class ConnectionTests(TransactionTestCase):
    def test_queries_are_not_compiled(self):
        """Whatever the server says."""
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL only")
        name = connection.ops.quote_name(connection.settings_dict["NAME"])
        with connection.cursor() as cursor:
            cursor.execute(f"ALTER DATABASE {name} SET jit = on")
        try:
            connections["default"].close()
            with connection.cursor() as cursor:
                cursor.execute("SHOW jit")
                self.assertEqual(cursor.fetchone(), ("off",))
        finally:
            with connection.cursor() as cursor:
                cursor.execute(f"ALTER DATABASE {name} RESET jit")

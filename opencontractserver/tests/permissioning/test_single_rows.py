"""A row that is shown, counted or changed by itself goes by the rule of its model.

Just like in a list: the rule also asks about a wall, or a legal hold, around that row.
"""

from concurrent.futures import ThreadPoolExecutor
from typing import Any, ClassVar
from unittest import skipUnless

from django.core.cache import cache
from django.db import connection, transaction
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from walls import barriers

from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import (
    RELATIONSHIP_LABEL,
    TOKEN_LABEL,
    Annotation,
    AnnotationLabel,
    CorpusReference,
    Embedding,
    LabelSet,
    Note,
    Relationship,
)
from opencontractserver.annotations.services import RelationshipService
from opencontractserver.badges.models import Badge, UserBadge
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
)
from opencontractserver.corpuses.models import Corpus, CorpusFolder
from opencontractserver.corpuses.services import (
    CorpusDocumentService,
    CorpusService,
    DocumentLifecycleService,
    FolderCRUDService,
    FolderDocumentService,
)
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.enrichment.services import CorpusReferenceService
from opencontractserver.enrichment.services.authority_namespace_service import (
    CORPUS_NOT_FOUND,
    AuthorityNamespaceService,
)
from opencontractserver.extracts.models import Extract, Fieldset
from opencontractserver.llms.tools.core_tools import (
    get_document_summary_at_version,
    get_document_summary_diff,
    get_document_summary_versions,
    search_corpus_documents,
)
from opencontractserver.shared.services.authorization.corpuses import folder_paths
from opencontractserver.shared.services.authorization.deletion import cascade_of
from opencontractserver.shared.services.base import BaseService
from opencontractserver.tasks.fork_tasks import fork_corpus
from opencontractserver.tests.helpers import execute_as, wait_for_a_blocked_query
from opencontractserver.tests.permissioning.test_ethical_walls import enforced
from opencontractserver.tests.permissioning.test_private_names import NamesTestCase
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.export_v2 import (
    package_corpus_folders,
    package_document_paths,
)
from opencontractserver.utils.import_v2 import import_corpus_folders
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)


class RowCase(NamesTestCase):
    """``colleague`` may do everything in the corpus and to its document."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        for row in (cls.corpus, cls.document):
            grant(cls.colleague, row, [P.CRUD])

    def screen(self, *rows):
        return barriers.screen("Screen", parties=[self.colleague], objects=list(rows))

    def made(self, model, **fields):
        """A row on the document, in the corpus."""
        about = {"document": self.document, "corpus": self.corpus}
        return model.objects.create(**{**about, "creator": self.owner, **fields})

    def label(self, text, kind=TOKEN_LABEL):
        return AnnotationLabel.objects.create(
            text=text, label_type=kind, creator=self.owner
        )

    def ask(self, query, **variables):
        return execute_as(self.colleague, query, **variables)


@enforced
class FolderTests(RowCase):
    """A folder is named to whoever can read it."""

    outer: ClassVar[CorpusFolder]
    middle: ClassVar[CorpusFolder]
    inner: ClassVar[CorpusFolder]

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        parent = None
        for name in ("outer", "middle", "inner"):
            parent = CorpusFolder.objects.create(
                name=name.title(), corpus=cls.corpus, parent=parent, creator=cls.owner
            )
            setattr(cls, name, parent)

    def file_in(self, folder):
        ok, error = FolderDocumentService.move_document_to_folder(
            self.owner, self.document, self.corpus, folder
        )
        self.assertTrue(ok, error)

    def test_the_folder_around_it_and_its_path(self):
        fields = "name path parent { name path }"
        queries = (
            (f"query ($id: ID!) {{ corpusFolder(id: $id) {{ {fields} }} }}", "inner"),
            (f"query ($id: ID!) {{ corpusFolders(corpusId: $id) {{ {fields} }} }}", ""),
        )

        def shown(query, folder):
            found = self.ask(query, id=self.gid(self.inner if folder else self.corpus))
            [rows] = found.values()
            [inner] = [
                row
                for row in ([rows] if folder else rows)
                if row["name"] == self.inner.name
            ]
            return inner["path"], inner["parent"]

        for query, folder in queries:
            with self.subTest(single=bool(folder)):
                self.assertEqual(
                    shown(query, folder),
                    ("Outer/Middle/Inner", {"name": "Middle", "path": "Outer/Middle"}),
                )
                wall = self.screen(self.outer)
                self.assertEqual(
                    shown(query, folder),
                    ("Middle/Inner", {"name": "Middle", "path": "Middle"}),
                )
                wall.delete()
                wall = self.screen(self.middle)
                self.assertEqual(shown(query, folder), ("Inner", None))
                wall.delete()

    def test_where_a_document_is_and_was(self):
        self.file_in(self.middle)
        self.file_in(self.outer)
        self.file_in(self.middle)
        query = """query ($id: ID!, $corpus: ID!) { document(id: $id) {
            folderInCorpus(corpusId: $corpus) { name }
            pathHistory(corpusId: $corpus) { moveCount events { folder { name } } }
        } }"""

        def shown():
            ids = {"id": self.gid(self.document), "corpus": self.gid(self.corpus)}
            found = self.ask(query, **ids)["document"]
            history = found["pathHistory"]
            self.assertEqual(history["moveCount"], 3)
            folders = [found["folderInCorpus"]]
            folders += [event["folder"] for event in history["events"]]
            return [folder and folder["name"] for folder in folders]

        self.assertEqual(shown(), ["Middle", None, "Middle", "Outer", "Middle"])
        self.screen(self.middle)
        self.assertEqual(shown(), [None, None, None, "Outer", None])

    def test_more_folders_and_moves_take_no_more_queries(self):
        folders = "{ folder { name path parent { name path } } }"
        query = f"""query ($id: ID!, $corpus: ID!) {{
            document(id: $id) {{ pathHistory(corpusId: $corpus) {{ events {folders} }} }}
            corpusFolders(corpusId: $corpus) {{
                path parent {{ name path }} children {{ path parent {{ name }} }}
            }}
            corpus(id: $corpus) {{ folders {{ path parent {{ name path }} }} }}
        }}"""
        ids = {"id": self.gid(self.document), "corpus": self.gid(self.corpus)}
        self.screen(self.outer)

        def cost():
            self.ask(query, **ids)  # Fills what outlives a request.
            with CaptureQueriesContext(connection) as captured:
                self.ask(query, **ids)
            return len(captured)

        self.file_in(self.inner)
        before = cost()
        for number in range(4):
            parent = CorpusFolder.objects.create(
                name=f"Parent {number}", corpus=self.corpus, creator=self.owner
            )
            self.file_in(
                CorpusFolder.objects.create(
                    name=f"Child {number}",
                    corpus=self.corpus,
                    parent=parent,
                    creator=self.owner,
                )
            )
        self.assertEqual(cost(), before)

    def export(self):
        folders = package_corpus_folders(self.corpus, user=self.colleague)
        paths = package_document_paths(self.corpus, user=self.colleague)
        [live] = [row for row in paths if row["is_current"]]
        return folders, live["folder_path"]

    def test_an_export_takes_along_what_its_maker_can_read(self):
        self.file_in(self.inner)
        everything, folder = self.export()
        self.assertEqual(
            [(row["path"], row["parent_id"]) for row in everything],
            [
                ("Outer", None),
                ("Outer/Middle", str(self.outer.pk)),
                ("Outer/Middle/Inner", str(self.middle.pk)),
            ],
        )
        self.assertEqual(folder, "Outer/Middle/Inner")

        self.screen(self.middle)
        readable, folder = self.export()
        shown = {row["path"]: row["parent_id"] for row in readable}
        self.assertEqual(shown, {"Outer": None, "Inner": None})
        self.assertEqual(folder, "Inner")
        copy = self.make_corpus("Copy", self.colleague)
        made = import_corpus_folders(readable, copy, self.colleague)
        self.assertEqual(
            {str(self.outer.pk): "Outer", str(self.inner.pk): "Inner"},
            {key: row.get_path() for key, row in made.items()},
        )
        self.file_in(self.middle)
        self.assertIsNone(self.export()[1])

    def test_folders_of_one_name_stay_apart_in_a_copy(self):
        """Two of them come to the top, where two others have been before."""
        for name in ("Notes", "Notes (2)"):
            CorpusFolder.objects.create(
                name=name, corpus=self.corpus, creator=self.owner
            )
        documents = [self.document, self.file(self.corpus, "Annex", self.owner)]
        for around, document in zip((self.outer, self.middle), documents):
            notes = CorpusFolder.objects.create(
                name="Notes", corpus=self.corpus, parent=around, creator=self.owner
            )
            ok, error = FolderDocumentService.move_document_to_folder(
                self.owner, document, self.corpus, notes
            )
            self.assertTrue(ok, error)

        def copy():
            """Where the documents are in a fork, and how many folders that has."""
            fork = CorpusService.create_fork(self.colleague, self.corpus)
            args = [str(fork.pk), [], "", [], [], [], str(self.colleague.pk)]
            self.assertEqual(fork_corpus.apply(args=args).get(), fork.pk)
            paths = DocumentPath.objects.live(corpus=fork).select_related("folder")
            places = {
                path.document.title.removeprefix("[FORK] "): path.folder.get_path()
                for path in paths
            }
            return places, CorpusFolder.objects.filter(corpus=fork).count()

        self.assertEqual(
            copy(), ({"Lease": "Outer/Notes", "Annex": "Outer/Middle/Notes"}, 7)
        )
        self.screen(self.outer, self.middle)
        places, count = copy()
        self.assertEqual(count, 5)
        self.assertEqual(set(places.values()), {"Notes (3)", "Notes (4)"})

    def test_an_agent_lists_files_with_the_folders_that_its_user_can_read(self):
        self.file_in(self.middle)

        def found(user=self.colleague, **options):
            rows = search_corpus_documents(
                corpus_id=self.corpus.pk, user_id=user and user.pk, **options
            )
            return [(row["folder_id"], row["folder_name"]) for row in rows]

        there = {"folder_id": self.middle.pk}
        self.assertEqual(found(), [(self.middle.pk, "Middle")])
        self.assertEqual(found(**there), [(self.middle.pk, "Middle")])
        self.screen(self.middle)
        self.assertEqual(found(), [(None, None)])
        self.assertEqual(found(**there), found(folder_id=10**9))
        self.assertEqual(found(self.owner, **there), [(self.middle.pk, "Middle")])

        with self.assertRaises(ValueError):
            found(None)
        Corpus.objects.filter(pk=self.corpus.pk).update(is_public=True)
        self.assertEqual(found(None), [(self.middle.pk, "Middle")])

    def test_a_path_ends_where_folders_are_in_each_other(self):
        rows = [(1, 2, "A"), (2, 1, "B"), (3, 1, "C"), (4, 4, "D"), (5, None, "E")]
        self.assertEqual(
            folder_paths(rows), {1: "B/A", 2: "B", 3: "B/A/C", 4: "D", 5: "E"}
        )
        self.file_in(self.inner)
        CorpusFolder.objects.filter(pk=self.outer.pk).update(parent=self.inner)
        query = """query ($id: ID!, $corpus: ID!) { document(id: $id) {
            folderInCorpus(corpusId: $corpus) { path } } }"""
        ids = {"id": self.gid(self.document), "corpus": self.gid(self.corpus)}
        folder = self.ask(query, **ids)["document"]["folderInCorpus"]
        self.assertTrue(folder["path"].endswith("Inner"))


class FolderTreeTests(TransactionTestCase):
    """The folders of a corpus are a tree, whoever changes it at the same time."""

    def setUp(self):
        self.owner = User.objects.create_user("owner")
        self.corpus = Corpus.objects.create(title="Matter", creator=self.owner)
        self.top = self.folder("Top")
        self.middle = self.folder("Middle", self.top)
        self.low = self.folder("Low", self.middle)
        self.other = self.folder("Other")

    def folder(self, name, parent=None):
        return CorpusFolder.objects.create(
            name=name, corpus=self.corpus, parent=parent, creator=self.owner
        )

    def move(self, folder, parent):
        return FolderCRUDService.move_folder(self.owner, folder, parent)

    def assert_paths(self, *expected):
        """Every folder is in the tree, and where it should be."""
        folders = CorpusFolder.objects.filter(corpus=self.corpus)
        self.assertEqual({row.get_path() for row in folders}, set(expected))
        self.assertEqual(len(expected), folders.without_tree_fields().count())

    @skipUnless(connection.vendor == "postgresql", "SQLite has no row locks")
    def test_two_folders_are_moved_into_each_other(self):
        def second():
            try:
                return self.move(self.other, self.low)
            finally:
                connection.close()

        with ThreadPoolExecutor(1) as pool:
            with transaction.atomic():
                self.assertEqual(self.move(self.top, self.other), (True, ""))
                waiting = pool.submit(second)
                wait_for_a_blocked_query()
                self.assertFalse(waiting.done())
            ok, error = waiting.result(timeout=10)
        self.assertFalse(ok)
        self.assertIn("one of its descendants", error)
        self.assert_paths(
            "Other", "Other/Top", "Other/Top/Middle", "Other/Top/Middle/Low"
        )

    @skipUnless(connection.vendor == "postgresql", "SQLite has no row locks")
    def test_documents_are_filed_while_a_folder_moves(self):
        document = Document.objects.create(title="Lease", creator=self.owner)

        def file_it():
            try:
                return DocumentPath.objects.create(
                    document=document,
                    corpus=self.corpus,
                    creator=self.owner,
                    path="/lease",
                    version_number=1,
                    is_current=True,
                    is_deleted=False,
                )
            finally:
                connection.close()

        with ThreadPoolExecutor(1) as pool, transaction.atomic():
            self.assertEqual(self.move(self.low, None), (True, ""))
            self.assertIsNotNone(pool.submit(file_it).result(timeout=10).pk)

    def test_a_folder_that_has_moved_since_it_was_loaded(self):
        """Renaming it leaves it there, and deleting it leaves the others where it is."""
        loaded = CorpusFolder.objects.get(pk=self.middle.pk)
        self.assertEqual(self.move(self.middle, None), (True, ""))
        self.assertEqual(self.move(self.top, self.low), (True, ""))
        update = FolderCRUDService.update_folder
        self.assertEqual(update(self.owner, loaded, name="Mid"), (True, ""))
        self.assert_paths("Mid", "Mid/Low", "Mid/Low/Top", "Other")

        loaded = CorpusFolder.objects.get(pk=self.middle.pk)
        self.assertEqual(self.move(self.middle, self.other), (True, ""))
        self.assertEqual(
            FolderCRUDService.delete_folder(self.owner, loaded), (True, "")
        )
        self.assert_paths("Other", "Other/Low", "Other/Low/Top")
        with self.assertRaises(CorpusFolder.DoesNotExist):
            self.move(self.middle, None)

    def test_the_documents_in_it_move_along(self):
        """Also if the folder was loaded with its place in the tree."""
        source = Document.objects.create(title="Lease", creator=self.owner)
        document, *_ = self.corpus.add_document(document=source, user=self.owner)
        FolderDocumentService.move_document_to_folder(
            self.owner, document, self.corpus, self.low
        )
        loaded = CorpusFolder.objects.get(pk=self.middle.pk)
        self.assertEqual(self.move(loaded, self.other), (True, ""))
        path = DocumentPath.objects.live(document=document).get().path
        self.assertTrue(path.startswith("/Other/Middle/Low/"), path)


@enforced
class CitationTests(RowCase):
    """A citation shows to whoever can read the annotation that cites."""

    def setUp(self):
        self.source = self.made(Annotation, raw_text="See the annex")
        CorpusReference.objects.create(
            corpus=self.corpus,
            reference_type="DOCUMENT",
            source_annotation=self.source,
            creator=self.owner,
        )

    def cited(self, viewer=None):
        """By every way to ask, the texts that cite."""
        viewer = viewer or self.colleague
        query = """query ($corpus: ID!) { corpusReferences(corpusId: $corpus) {
            edges { node { sourceAnnotation { rawText } } } } }"""
        data = execute_as(viewer, query, corpus=self.gid(self.corpus))
        edges = data["corpusReferences"]["edges"]
        by_source = CorpusReferenceService.visible_to_user_by_source(viewer)
        found = [edge["node"]["sourceAnnotation"]["rawText"] for edge in edges]
        self.assertEqual(len(found), by_source.count())
        return found

    def test_a_wall_around_the_annotation(self):
        self.assertEqual(self.cited(), ["See the annex"])
        wall = self.screen(self.source)
        self.assertEqual(self.cited(), [])
        self.assertEqual(self.cited(self.owner), ["See the annex"])
        wall.delete()
        self.assertEqual(self.cited(), ["See the annex"])

    def test_what_a_private_run_found(self):
        analyzer = Analyzer.objects.create(
            id="tasks.a", task_name="tasks.a", creator=self.owner
        )
        runs: dict[str, Any] = {
            "created_by_analysis": Analysis.objects.create(
                analyzer=analyzer, analyzed_corpus=self.corpus, creator=self.owner
            ),
            "created_by_extract": Extract.objects.create(
                name="E",
                corpus=self.corpus,
                fieldset=Fieldset.objects.create(name="F", creator=self.owner),
                creator=self.owner,
            ),
        }
        for field, run in runs.items():
            with self.subTest(field):
                Annotation.objects.filter(pk=self.source.pk).update(
                    **{**dict.fromkeys(runs), field: run}
                )
                self.assertEqual(self.cited(), [])
                self.assertEqual(self.cited(self.owner), ["See the annex"])
                grant(self.colleague, run, [P.READ])
                self.assertEqual(self.cited(), ["See the annex"])


@enforced
class CountTests(RowCase):
    """A number counts what the person could look at."""

    def test_relationships_of_a_document(self):
        duty, right = (
            self.label(name, RELATIONSHIP_LABEL) for name in ("Duty", "Right")
        )
        analysis = Analysis.objects.create(
            analyzer=Analyzer.objects.create(
                id="tasks.a", task_name="tasks.a", creator=self.owner
            ),
            analyzed_corpus=self.corpus,
            creator=self.owner,
        )
        kept = self.made(Relationship, relationship_label=duty)
        self.made(Relationship, relationship_label=duty)
        self.made(Relationship, relationship_label=right, analysis=analysis)
        query = """query ($id: ID!, $corpus: ID!) {
            document(id: $id) { relationshipSummary(corpusId: $corpus) } }"""

        def summary():
            ids = {"id": self.gid(self.document), "corpus": self.gid(self.corpus)}
            return self.ask(query, **ids)["document"]["relationshipSummary"]

        def listed():
            rows = RelationshipService.get_corpus_relationships(
                self.corpus.pk, self.colleague
            )
            return rows.count()

        self.assertEqual(summary(), {"total": 3, "by_type": {"Duty": 2, "Right": 1}})
        self.assertEqual(listed(), 3)
        self.screen(kept)
        self.assertEqual(summary(), {"total": 2, "by_type": {"Duty": 1, "Right": 1}})
        self.assertEqual(listed(), 2)

    def test_messages(self):
        thread = Conversation.objects.create(
            title="Rent",
            chat_with_corpus=self.corpus,
            conversation_type=ConversationTypeChoices.THREAD,
            creator=self.owner,
        )
        User.objects.filter(pk=self.owner.pk).update(is_profile_public=True)
        messages = [
            ChatMessage.objects.create(
                conversation=thread, msg_type="HUMAN", content=text, creator=self.owner
            )
            for text in ("Ten", "Twelve", "Thirteen")
        ]
        query = """query ($corpus: ID) {
            communityStats(corpusId: $corpus) {
                totalMessages messagesThisWeek activeUsersThisWeek
            }
            leaderboard(metric: MESSAGES, corpusId: $corpus) {
                entries { score }
            } }"""

        def counted(viewer):
            data = execute_as(viewer, query, corpus=self.gid(self.corpus))
            stats = data["communityStats"]
            self.assertEqual(stats["totalMessages"], stats["messagesThisWeek"])
            [entry] = data["leaderboard"]["entries"]
            self.assertEqual(entry["score"], stats["totalMessages"])
            return stats["totalMessages"], stats["activeUsersThisWeek"]

        # The numbers are cached for a while, and counted again behind another wall.
        self.addCleanup(cache.clear)
        cache.clear()
        for _ in range(2):
            self.assertEqual(counted(self.colleague), (3, 1))
        self.screen(messages[0])
        self.assertEqual(counted(self.colleague), (2, 1))
        self.assertEqual(counted(self.owner), (3, 1))

    def test_own_messages_in_conversations_that_are_closed(self):
        """Their author reads them. The numbers are about open conversations."""
        User.objects.filter(pk=self.colleague.pk).update(is_profile_public=True)
        open_one, deleted = (
            Conversation.objects.create(
                title=title,
                chat_with_corpus=self.corpus,
                conversation_type=ConversationTypeChoices.THREAD,
                creator=self.owner,
            )
            for title in ("Open", "Deleted")
        )
        for thread in (open_one, deleted):
            ChatMessage.objects.create(
                conversation=thread,
                msg_type="HUMAN",
                content="Ten",
                creator=self.colleague,
            )
        query = """{ communityStats { totalMessages }
            leaderboard(metric: MESSAGES) { entries { score } } }"""

        def counted():
            cache.clear()
            data = self.ask(query)
            scores = [row["score"] for row in data["leaderboard"]["entries"]]
            return data["communityStats"]["totalMessages"], scores

        self.addCleanup(cache.clear)
        self.assertEqual(counted(), (2, [2]))
        deleted.soft_delete_thread(self.owner)
        self.assertEqual(counted(), (1, [1]))
        grant(self.colleague, self.corpus, [])
        mine = ChatMessage.objects.visible_to_user(self.colleague)
        self.assertTrue(mine.filter(conversation=open_one).exists())
        self.assertEqual(counted(), (0, []))


@enforced
class RevisionTests(RowCase):
    """The newest version is the newest that the person can read."""

    def test_a_summary(self):
        for text in ("First", "Second"):
            newest = self.document.update_summary(
                new_content=text, author=self.owner, corpus=self.corpus
            )
        query = """query ($id: ID!, $corpus: ID!) { document(id: $id) {
            currentSummaryVersion(corpusId: $corpus) summaryContent(corpusId: $corpus)
            summaryRevisions(corpusId: $corpus) { version } } }"""

        def shown(corpus=None):
            ids = {
                "id": self.gid(self.document),
                "corpus": self.gid(corpus or self.corpus),
            }
            found = self.ask(query, **ids)["document"]
            versions = [row["version"] for row in found["summaryRevisions"]]
            return found["currentSummaryVersion"], found["summaryContent"], versions

        self.assertEqual(shown(), (2, "Second", [1, 2]))
        self.screen(newest)
        self.assertEqual(shown(), (1, "First", [1]))
        self.assertEqual(shown(self.make_corpus("Other", self.owner)), (0, "", []))

    def test_what_an_agent_reads_of_a_summary(self):
        for text in ("First", "Second"):
            newest = self.document.update_summary(
                new_content=text, author=self.owner, corpus=self.corpus
            )
        place = self.document.pk, self.corpus.pk
        me = {"user_id": self.colleague.pk}

        def versions(**who):
            rows = get_document_summary_versions(*place, **who)
            return [row["version"] for row in rows]

        self.assertEqual(versions(**me), [2, 1])
        self.assertIn("+Second", get_document_summary_diff(*place, 1, 2, **me)["diff"])
        self.assertEqual(get_document_summary_at_version(*place, 2, **me), "Second")
        self.screen(newest)
        self.assertEqual(versions(**me), [1])
        with self.assertRaisesMessage(ValueError, "not found"):
            get_document_summary_diff(*place, 1, 2, **me)
        with self.assertRaisesMessage(ValueError, "not found"):
            get_document_summary_at_version(*place, 2, **me)
        self.assertEqual(versions(user_id=self.owner.pk), [2, 1])
        with self.assertRaisesMessage(ValueError, "does not exist"):
            versions()  # A visitor.
        Corpus.objects.filter(pk=self.corpus.pk).update(is_public=True)
        self.assertEqual(versions(), [2, 1])

    def test_a_note(self):
        note = self.made(Note, title="N", content="First")
        newest = note.version_up(new_content="Second", author=self.owner)
        query = """query ($id: ID!) { note(id: $id) {
            currentVersion revisions { version } } }"""

        def shown():
            found = self.ask(query, id=self.gid(note))["note"]
            return found["currentVersion"], [
                row["version"] for row in found["revisions"]
            ]

        self.assertEqual(shown(), (2, [1, 2]))
        self.screen(newest)
        self.assertEqual(shown(), (1, [1]))


@enforced
class ChangeTests(RowCase):
    """What has to stay stays, also if it goes along with something else."""

    def send(self, mutation, kind, **variables):
        """``mutation`` with one ID, or a list of them."""
        [(name, value)] = variables.items()
        query = f"""mutation ($value: {kind}) {{
            {mutation}({name}: $value) {{ ok message }} }}"""
        return self.ask(query, value=value)[mutation]

    def test_an_award_of_a_badge_that_has_to_stay_as_it_is(self):
        badge = Badge.objects.create(
            name="Closer",
            description="x",
            icon="Trophy",
            badge_type="CORPUS",
            corpus=self.corpus,
            is_public=True,
            creator=self.owner,
        )
        award = UserBadge.objects.create(
            user=self.owner, badge=badge, corpus=self.corpus
        )

        def revoke():
            return self.send("revokeBadge", "ID!", userBadgeId=self.gid(award))

        refused = {"ok": False, "message": "User badge not found"}
        for wall in (
            lambda: barriers.hold("Kept", [badge], ["badges.update_badge"]),
            lambda: self.screen(badge),
            lambda: self.screen(award),
        ):
            around = wall()
            self.assertEqual(revoke(), refused)
            around.delete()
        self.assertTrue(UserBadge.objects.exists())
        self.assertTrue(revoke()["ok"])
        self.assertFalse(UserBadge.objects.exists())
        self.assertEqual(revoke(), refused)

    def test_an_award_of_a_badge_of_the_installation(self):
        """Not public, and not made by the administrator who takes it back."""
        root = User.objects.create_superuser("root", password="x")
        badge = Badge.objects.create(
            name="Founder",
            description="x",
            icon="Trophy",
            badge_type="GLOBAL",
            creator=self.owner,
        )
        award = UserBadge.objects.create(user=self.owner, badge=badge)
        query = "mutation ($id: ID!) { revokeBadge(userBadgeId: $id) { ok } }"

        def revoke(user):
            return execute_as(user, query, id=self.gid(award))["revokeBadge"]["ok"]

        self.assertFalse(revoke(self.owner))
        hold = barriers.hold("Kept", [badge], ["badges.update_badge"])
        self.assertFalse(revoke(root))
        hold.delete()
        self.assertTrue(revoke(root))

    def test_labels_of_a_set(self):
        labels = [self.label(text) for text in ("Price", "Term")]
        label_set = LabelSet.objects.create(title="Labels", creator=self.owner)
        label_set.annotation_labels.add(*labels)
        grant(self.colleague, label_set, [P.CRUD])
        query = """mutation ($labels: [String]!, $set: String!) {
            removeAnnotationLabelsFromLabelset(labelIds: $labels, labelsetId: $set) {
                ok } }"""

        def remove():
            ids = [self.gid(label) for label in labels]
            answer = self.ask(query, labels=ids, set=self.gid(label_set))
            self.assertTrue(answer["removeAnnotationLabelsFromLabelset"]["ok"])
            return [label.text for label in label_set.annotation_labels.all()]

        wall = self.screen(labels[0])
        self.assertEqual(remove(), ["Price"])
        wall.delete()
        self.assertEqual(remove(), [])

    def test_an_annotation_whose_citation_is_kept(self):
        """A corpus on hold keeps what it has of a document that is not its own."""
        annotation = self.made(Annotation, raw_text="See the annex", corpus=None)
        elsewhere = self.make_corpus("Other", self.owner)
        CorpusReference.objects.create(
            corpus=elsewhere,
            reference_type="DOCUMENT",
            source_annotation=annotation,
            creator=self.owner,
        )
        wall = barriers.hold("Kept", [elsewhere], ["corpuses.remove_corpus"])
        ids = {"annotationId": self.gid(annotation)}
        for mutation in ("removeAnnotation", "removeDocTypeAnnotation"):
            with self.subTest(mutation):
                answer = self.send(mutation, "String!", **ids)
                self.assertFalse(answer["ok"])
                self.assertIn("have to be kept", answer["message"])
                self.assertTrue(CorpusReference.objects.exists())
        wall.delete()
        self.assertTrue(self.send(mutation, "String!", **ids)["ok"])
        self.assertFalse(Annotation.objects.exists())

    def test_relationships_all_or_none(self):
        """One of them has a vector that is kept with another document."""
        rows = [self.made(Relationship) for _ in range(3)]
        elsewhere = self.file(self.make_corpus("Other", self.owner), "B", self.owner)
        Embedding.objects.create(
            relationship=rows[0],
            document=elsewhere,
            embedder_path="x",
            creator=self.owner,
        )
        ids = [self.gid(row) for row in rows]
        wall = barriers.hold("Kept", [elsewhere], ["documents.remove_document"])

        def one(gid):
            return self.send("removeRelationship", "String!", relationshipId=gid)

        def all_of_them():
            return self.send("removeRelationships", "[String]", relationshipIds=ids)

        for answer in (one(ids[0]), all_of_them()):
            self.assertFalse(answer["ok"])
            self.assertIn("have to be kept", answer["message"])
        self.assertEqual(Relationship.objects.count(), 3)
        self.assertTrue(one(ids.pop())["ok"])
        wall.delete()
        self.assertTrue(all_of_them()["ok"])
        self.assertFalse(Relationship.objects.exists())

    def test_more_rows_to_delete_take_no_more_queries(self):
        barriers.hold("Kept", [self.corpus], ["corpuses.remove_corpus"])
        costs = []
        for count in (1, 5):
            rows = [self.made(Relationship) for _ in range(count)]
            with CaptureQueriesContext(connection) as captured:
                self.assertEqual(
                    BaseService.require_all_deletable(rows, self.colleague), ""
                )
            costs.append(len(captured))
        self.assertEqual(costs[0], costs[1])

    def test_a_link_between_documents_takes_nothing_along(self):
        """So the right to delete it is all that ``deleteDocumentRelationship`` asks."""
        self.assertEqual(cascade_of("documents.DocumentRelationship"), ())


@enforced
class FilingTests(RowCase):
    """One document is moved, renamed and trashed by the rules for many of them."""

    def attempts(self, user, document):
        folder, _ = CorpusFolder.objects.get_or_create(
            name="Drafts", corpus=self.corpus, creator=self.owner
        )
        file = FolderDocumentService
        return (
            file.move_document_to_folder(user, document, self.corpus, folder)[:2],
            file.rename_document(user, document, self.corpus, "Other")[:2],
            DocumentLifecycleService.soft_delete_document(user, document, self.corpus),
        )

    def test_a_document_is_taken_out_of_the_corpus(self):
        remove = CorpusDocumentService.remove_document_from_corpus
        elsewhere = self.file(self.make_corpus("Other", self.owner), "B", self.owner)
        wall = self.screen(self.document)
        self.assertEqual(
            remove(self.colleague, self.document, self.corpus),
            remove(self.colleague, elsewhere, self.corpus),
        )
        self.assertTrue(DocumentPath.objects.live(document=self.document).exists())
        wall.delete()
        done = remove(self.colleague, self.document, self.corpus)
        self.assertEqual(done, (True, ""))

    def test_a_document_behind_a_wall(self):
        elsewhere = self.file(self.make_corpus("Other", self.owner), "B", self.owner)
        wall = self.screen(self.document)
        before = DocumentPath.objects.filter(document=self.document).count()
        missing = self.attempts(self.colleague, elsewhere)
        self.assertEqual({ok for ok, _ in missing}, {False})
        self.assertEqual(self.attempts(self.colleague, self.document), missing)
        paths = DocumentPath.objects.filter(document=self.document)
        self.assertEqual(paths.count(), before)
        wall.delete()
        done = self.attempts(self.colleague, self.document)
        self.assertEqual(done, ((True, ""),) * 3)

    def test_a_document_that_is_on_hold(self):
        """Filing it changes the corpus."""
        names = ["documents.update_document", "documents.remove_document"]
        barriers.hold("Kept", [self.document], names)
        done = self.attempts(self.colleague, self.document)
        self.assertEqual(done, ((True, ""),) * 3)


@enforced
class AuthorityCorpusTests(NamesTestCase):
    """A body of law is linked to a corpus that the administrator can read."""

    def test_which_corpus_it_can_be(self):
        root = User.objects.create_superuser("root", password="x")
        service = AuthorityNamespaceService
        linked = service.create(root, prefix="usc", display_name="U.S. Code").obj
        assert linked is not None

        def attempts(corpus_id):
            """A new one, and the one from above."""
            new = service.create(
                root, prefix="cfr", display_name="C", authority_corpus_id=corpus_id
            )
            if new.obj is not None:
                new.obj.delete()
            changed = service.update(root, pk=linked.pk, authority_corpus_id=corpus_id)
            return [(answer.ok, answer.error) for answer in (new, changed)]

        refused = [(False, CORPUS_NOT_FOUND)] * 2
        self.assertEqual(attempts(10**9), refused)
        self.assertEqual(attempts(self.corpus.pk), refused)
        grant(root, self.corpus, [P.READ])
        self.assertEqual(attempts(self.corpus.pk), [(True, "")] * 2)
        barriers.screen("Screen", parties=[root], objects=[self.corpus])
        # A form sends along the one that is linked already.
        self.assertEqual(attempts(self.corpus.pk), [refused[0], (True, "")])
        other = self.make_corpus("Other", self.owner)
        self.assertEqual(attempts(other.pk), refused)
        self.assertTrue(service.update(root, pk=linked.pk, authority_corpus_id=None).ok)
        linked.refresh_from_db()
        self.assertIsNone(linked.authority_corpus_id)

"""What a request names, and what an answer repeats, goes by the rule of that row."""

import io
import json
import zipfile
from typing import Any
from unittest.mock import patch

from django.contrib.auth.models import Group
from django.core.files.base import ContentFile
from django.test import override_settings
from rest_framework.test import APIClient
from walls import barriers
from walls.shortcuts import assign_perm

from opencontractserver.analyzer.models import Analysis, Analyzer
from opencontractserver.annotations.models import (
    Annotation,
    AnnotationLabel,
    LabelSet,
    Note,
)
from opencontractserver.badges.models import Badge, UserBadge
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
)
from opencontractserver.corpuses.models import Corpus, TemporaryFileHandle
from opencontractserver.document_imports.services import import_documents_zip_for_user
from opencontractserver.documents.models import (
    Document,
    DocumentProcessingStatus,
    DocumentRelationship,
    PipelineSettings,
)
from opencontractserver.enrichment.constants import DOC_REL_RUN_KEY
from opencontractserver.tasks.import_tasks import process_documents_zip
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.permissioning.test_private_names import NamesTestCase
from opencontractserver.tests.test_ingestion_readiness import ReadinessFixtures
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.packaging import unpack_corpus_from_export
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user as grant,
)
from opencontractserver.worker_uploads.models import WorkerAccount
from opencontractserver.worker_uploads.services import CorpusAccessTokenService

LISTED = "opencontractserver.pipeline.embedders.sent_transformer_microservice.MicroserviceEmbedder"
OTHER = "opencontractserver.pipeline.embedders.openai_embedder.OpenAIEmbedder"
PARSER = "opencontractserver.pipeline.parsers.oc_text_parser.TxtParser"


class RecipientTests(NamesTestCase):
    """A badge goes to people whose profile the awarder can open."""

    AWARD = """mutation ($badge: ID!, $user: ID!, $corpus: ID) {
        awardBadge(badgeId: $badge, userId: $user, corpusId: $corpus) { ok message }
    }"""

    def setUp(self):
        User.objects.filter(pk=self.colleague.pk).update(is_profile_public=False)
        self.badge = Badge.objects.create(
            name="Closer",
            description="x",
            icon="Trophy",
            badge_type="CORPUS",
            corpus=self.corpus,
            creator=self.owner,
        )

    def award(self, awarder, badge=None, user_id=None):
        badge = badge or self.badge
        return execute_as(
            awarder,
            self.AWARD,
            badge=self.gid(badge),
            user=to_global_id("UserType", user_id or self.colleague.pk),
            corpus=self.gid(badge.corpus) if badge.corpus else None,
        )["awardBadge"]

    def test_a_private_profile_and_a_missing_one_get_one_answer(self):
        hidden = self.award(self.owner)
        self.assertEqual(hidden, self.award(self.owner, user_id=10**9))
        self.assertEqual(hidden, {"ok": False, "message": "User not found"})
        self.assertFalse(UserBadge.objects.exists())

    def test_people_who_work_on_the_corpus_and_public_profiles(self):
        grant(self.colleague, self.corpus, [P.READ, P.UPDATE])
        self.assertTrue(self.award(self.owner)["ok"])
        UserBadge.objects.all().delete()
        grant(self.colleague, self.corpus, [])
        User.objects.filter(pk=self.colleague.pk).update(is_profile_public=True)
        self.assertTrue(self.award(self.owner)["ok"])

    def test_people_who_work_on_it_through_a_group(self):
        team = Group.objects.create(name="Litigation")
        self.colleague.groups.add(team)
        self.assertFalse(self.award(self.owner)["ok"])
        assign_perm("read_corpus", team, self.corpus)
        self.assertTrue(self.award(self.owner)["ok"])

    def test_administrators_award_global_badges_to_anybody(self):
        root = User.objects.create_superuser("root", password="x")
        badge = Badge.objects.create(
            name="Founder",
            description="x",
            icon="Trophy",
            badge_type="GLOBAL",
            creator=root,
        )
        self.assertTrue(self.award(root, badge)["ok"])


class NotificationQuoteTests(NamesTestCase):
    """A notification repeats a message for as long as that can be opened."""

    QUERY = "{ notifications { edges { node { notificationType data } } } }"

    def setUp(self):
        grant(self.colleague, self.corpus, [P.READ])
        self.thread = Conversation.objects.create(
            title="Price",
            chat_with_corpus=self.corpus,
            conversation_type=ConversationTypeChoices.THREAD,
            creator=self.owner,
        )
        first, _ = (
            ChatMessage.objects.create(
                conversation=self.thread,
                msg_type="HUMAN",
                content=text,
                creator=self.colleague,
            )
            for text in ("What is the floor?", "And the cap?")
        )
        self.reply = ChatMessage.objects.create(
            conversation=self.thread,
            parent_message=first,
            msg_type="HUMAN",
            content="Ten",
            creator=self.owner,
        )
        ChatMessage.objects.create(
            conversation=self.thread,
            msg_type="HUMAN",
            content="Twelve @colleague",
            creator=self.owner,
        )

    def shown(self):
        edges = execute_as(self.colleague, self.QUERY)["notifications"]["edges"]
        found: dict[str, list] = {}
        for edge in edges:
            found.setdefault(edge["node"]["notificationType"], []).append(
                json.loads(edge["node"]["data"])
            )
        return found

    def quotes(self):
        keys = {"thread_title", "reply_content_preview", "mention_context"}
        return {
            value
            for rows in self.shown().values()
            for data in rows
            for key, value in data.items()
            if key in keys
        }

    def test_while_the_thread_is_open(self):
        self.assertIn("Price", self.quotes())
        self.assertIn("Ten", self.quotes())

    def test_after_the_corpus_is_closed_to_them(self):
        before = self.shown()
        grant(self.colleague, self.corpus, [])
        self.assertEqual(self.quotes(), set())
        # The notifications themselves stay, with what they say about nothing else.
        after = self.shown()
        self.assertEqual(
            {kind: len(rows) for kind, rows in after.items()},
            {kind: len(rows) for kind, rows in before.items()},
        )
        self.assertIn("parent_message_id", after["REPLY"][0])

    def test_after_the_message_is_deleted(self):
        self.reply.soft_delete_message(moderator=self.owner)
        self.assertNotIn("Ten", self.quotes())
        self.assertIn("Price", self.quotes())

    def test_the_reason_of_a_moderator(self):
        """The author of a deleted message learns it while they can read the thread."""

        def reasons():
            shown = self.shown()
            return [row.get("reason") for row in shown["MESSAGE_DELETED"]]

        for number in range(2):
            message = ChatMessage.objects.create(
                conversation=self.thread,
                msg_type="HUMAN",
                content="x",
                creator=self.colleague,
            )
            message.soft_delete_message(moderator=self.owner, reason=f"Off {number}")
        self.assertCountEqual(reasons(), ["Off 0", "Off 1"])
        self.thread.soft_delete_thread(moderator=self.owner, reason="Done")
        self.assertCountEqual(reasons(), ["Off 0", "Off 1"])
        grant(self.colleague, self.corpus, [])
        self.assertEqual(reasons(), [None, None])


class NamedByIdTests(NamesTestCase):
    def setUp(self):
        grant(self.colleague, self.corpus, [P.READ])
        analyzer = Analyzer.objects.create(
            id="tasks.a", task_name="tasks.a", creator=self.owner
        )
        self.analysis = Analysis.objects.create(
            analyzer=analyzer, analyzed_corpus=self.corpus, creator=self.owner
        )

    def test_notes_of_an_annotation(self):
        common = {
            "document": self.document,
            "corpus": self.corpus,
            "creator": self.owner,
        }
        rows = {
            "theirs": Annotation.objects.create(
                created_by_analysis=self.analysis, **common
            ),
            "everybody's": Annotation.objects.create(**common),
        }
        for annotation in rows.values():
            Note.objects.create(title="N", annotation=annotation, **common)
        query = """query ($id: ID) { notes(annotationId: $id) {
            edges { node { title } } } }"""
        for whose, annotation in rows.items():
            for viewer, count in (
                (self.owner, 1),
                (self.colleague, int(whose == "everybody's")),
            ):
                with self.subTest(whose, viewer=viewer.slug):
                    found = execute_as(viewer, query, id=self.gid(annotation))
                    self.assertEqual(len(found["notes"]["edges"]), count)

    def test_what_a_link_between_documents_says(self):
        target = self.file(self.corpus, "Annex", self.owner)
        label = AnnotationLabel.objects.create(text="cites", creator=self.owner)
        link = DocumentRelationship.objects.create(
            source_document=self.document,
            target_document=target,
            corpus=self.corpus,
            creator=self.owner,
            annotation_label=label,
            relationship_type="RELATIONSHIP",
        )
        query = """query ($corpus: ID) { documentRelationships(corpusId: $corpus) {
            edges { node { data } } } }"""
        for stored, shown in (
            ({DOC_REL_RUN_KEY: self.analysis.pk}, {}),
            ({DOC_REL_RUN_KEY: 1, "note": "x"}, {"note": "x"}),
            ({"note": "x"}, {"note": "x"}),
            (None, None),
        ):
            DocumentRelationship.objects.filter(pk=link.pk).update(data=stored)
            found = execute_as(self.owner, query, corpus=self.gid(self.corpus))
            edges = found["documentRelationships"]["edges"]
            with self.subTest(stored=stored):
                self.assertEqual([edge["node"]["data"] for edge in edges], [shown])

    def test_an_edit_keeps_the_link_of_the_enrichment(self):
        target = self.file(self.corpus, "Annex", self.owner)
        names = {
            "corpus": self.gid(self.corpus),
            "source": self.gid(self.document),
            "target": self.gid(target),
        }
        made = execute_as(
            self.owner,
            """mutation ($corpus: String!, $source: String!, $target: String!,
                         $data: GenericScalar) {
                createDocumentRelationship(
                    corpusId: $corpus, sourceDocumentId: $source,
                    targetDocumentId: $target, relationshipType: "NOTES", data: $data
                ) { ok message documentRelationship { id } } }""",
            data={DOC_REL_RUN_KEY: 5, "note": "x"},
            **names,
        )["createDocumentRelationship"]
        self.assertTrue(made["ok"], made)
        link = DocumentRelationship.objects.get(source_document=self.document)
        self.assertEqual(link.data, {"note": "x"})

        for stored, sent, kept in (
            ({DOC_REL_RUN_KEY: 5}, {"note": "y"}, {DOC_REL_RUN_KEY: 5, "note": "y"}),
            ({DOC_REL_RUN_KEY: 5}, {DOC_REL_RUN_KEY: 6}, {DOC_REL_RUN_KEY: 5}),
            ({"note": "x"}, {DOC_REL_RUN_KEY: 6, "a": 1}, {"a": 1}),
        ):
            DocumentRelationship.objects.filter(pk=link.pk).update(data=stored)
            done = execute_as(
                self.owner,
                """mutation ($id: String!, $data: GenericScalar) {
                    updateDocumentRelationship(documentRelationshipId: $id, data: $data)
                    { ok message } }""",
                id=made["documentRelationship"]["id"],
                data=sent,
            )["updateDocumentRelationship"]
            link.refresh_from_db()
            with self.subTest(stored=stored, sent=sent):
                self.assertTrue(done["ok"], done)
                self.assertEqual(link.data, kept)

    def test_the_account_of_an_upload_token(self):
        root = User.objects.create_superuser("root", password="x")
        account = WorkerAccount.create_with_user(name="parser", creator=root)

        def issue(user, pk=account.pk):
            result = CorpusAccessTokenService.create_token(
                user, worker_account_id=pk, corpus_id=self.corpus.pk
            )
            return result.ok, result.error

        self.assertEqual(issue(self.owner), (True, ""))
        WorkerAccount.objects.filter(pk=account.pk).update(is_active=False)
        self.assertEqual(issue(self.owner), issue(self.owner, 10**9))
        self.assertEqual(issue(self.owner)[0], False)
        self.assertEqual(issue(root), (True, ""))  # They see the switched-off ones.


class EmbedderChoiceTests(NamesTestCase):
    """A corpus can use the embedders that the administrators left switched on."""

    def setUp(self):
        pipeline = PipelineSettings.get_instance(use_cache=False)
        pipeline.enabled_components = [LISTED]
        pipeline.save()
        self.empty = self.make_corpus("Empty", self.owner)

    def choose(self, embedder):
        """Every way to choose one, and whether it went through."""
        calls = {
            "createCorpus": (
                "createCorpus(title: $title, preferredEmbedder: $path) { ok message }",
                {"title": f"New {embedder}"},
            ),
            "updateCorpus": (
                "updateCorpus(id: $id, preferredEmbedder: $path) { ok message }",
                {"id": self.gid(self.empty)},
            ),
            "forkCorpus": (
                "forkCorpus(corpusId: $corpus, preferredEmbedder: $path) {ok message}",
                {"corpus": self.gid(self.corpus)},
            ),
            "reEmbedCorpus": (
                "reEmbedCorpus(corpusId: $text, newEmbedder: $path) { ok message }",
                {"text": self.gid(self.corpus)},
            ),
        }
        types = {
            "title": "String",
            "id": "String!",
            "corpus": "String!",
            "text": "String!",
        }
        found = {}
        for name, (call, variables) in calls.items():
            (key,) = variables
            data = execute_as(
                self.owner,
                f"mutation ($path: String!, ${key}: {types[key]}) {{ {call} }}",
                path=embedder,
                **variables,
            )
            found[name] = data[name]
        return found

    def test_each_way_to_choose_one(self):
        for embedder, ok in ((OTHER, False), (LISTED, True)):
            for name, answer in self.choose(embedder).items():
                with self.subTest(name, embedder=embedder.rpartition(".")[2]):
                    self.assertEqual(answer["ok"], ok, answer)
                    if not ok:
                        self.assertIn("not enabled", answer["message"])
        self.empty.refresh_from_db()
        self.assertEqual(self.empty.preferred_embedder, LISTED)

    def test_it_has_to_be_an_embedder(self):
        for enabled in ([], [LISTED, PARSER]):
            pipeline = PipelineSettings.get_instance(use_cache=False)
            pipeline.enabled_components = enabled
            pipeline.save()
            for path in (PARSER, "os.path.nonsense", "nowhere"):
                for name, answer in self.choose(path).items():
                    with self.subTest(name, path=path, enabled=len(enabled)):
                        self.assertFalse(answer["ok"])
        # Elsewhere no name means the default, and here there is nothing to change to.
        self.assertFalse(self.choose("")["reEmbedCorpus"]["ok"])

    def test_an_archive_names_one(self):
        """The corpus gets the default of this installation instead of one it lacks."""
        label_set = LabelSet.objects.create(title="Archive", creator=self.owner)
        for path, expected in ((LISTED, LISTED), (OTHER, None), (None, None)):
            with self.subTest(path=path):
                archive: Any = {
                    "title": "Archive",
                    "description": "",
                    "icon_name": "",
                    "icon_data": None,
                    "post_processors": [],
                    "preferred_embedder": path,
                }
                corpus = unpack_corpus_from_export(
                    archive,
                    user=self.owner,
                    label_set_id=label_set.pk,
                    corpus_id=None,
                )
                assert corpus is not None
                corpus.refresh_from_db()
                wanted = expected or self.empty.preferred_embedder
                self.assertEqual(corpus.preferred_embedder, wanted)

    def test_the_one_that_a_corpus_has_can_stay(self):
        """It is switched off later, and an edit sends it along."""
        Corpus.objects.filter(pk=self.empty.pk).update(preferred_embedder=OTHER)
        done = execute_as(
            self.owner,
            """mutation ($id: String!, $path: String) { updateCorpus(
                id: $id, title: "New", preferredEmbedder: $path) { ok message } }""",
            id=self.gid(self.empty),
            path=OTHER,
        )
        self.assertTrue(done["updateCorpus"]["ok"], done)


@override_settings(WALLS_ENFORCE_WALLS=True)
class PersonalImportTests(NamesTestCase):
    """An archive that names no corpus goes to the personal one, by the same rules."""

    def test_public_documents_take_the_right_to_publish_there(self):
        User.objects.filter(pk=self.owner.pk).update(is_usage_capped=False)
        self.owner.refresh_from_db()
        personal = Corpus.get_or_create_personal_corpus(self.owner)
        refused = []
        with patch(
            "opencontractserver.document_imports.services.process_documents_zip"
        ):
            for walled in (False, True):
                if walled:
                    barriers.hold(
                        "Hold",
                        objects=[personal],
                        permissions=["corpuses.permission_corpus"],
                    )
                for make_public in (False, True):
                    for corpus_id in (None, personal.pk):
                        result = import_documents_zip_for_user(
                            user=self.owner,
                            zip_source=b"PK\x05\x06" + b"\x00" * 18,
                            make_public=make_public,
                            add_to_corpus_id=corpus_id,
                        )
                        refused.append((walled, make_public, result.error is not None))
        self.assertEqual(
            refused,
            [
                (walled, public, walled and public)
                for walled in (False, True)
                for public in (False, True)
                for _ in range(2)
            ],
        )


@override_settings(WALLS_ENFORCE_WALLS=True)
class PersonalImportTaskTests(NamesTestCase):
    def test_the_task_asks_again(self):
        """The right to publish there can go while the archive waits."""
        personal = Corpus.get_or_create_personal_corpus(self.owner)
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as file:
            file.writestr("note.txt", "Rent is 10")

        def run():
            handle = TemporaryFileHandle.objects.create(
                file=ContentFile(archive.getvalue(), name="a.zip")
            )
            return process_documents_zip.apply(
                args=(handle.pk, self.owner.pk, "job"), kwargs={"make_public": True}
            ).get()

        barriers.hold(
            "Hold", objects=[personal], permissions=["corpuses.permission_corpus"]
        )
        result = run()
        self.assertTrue(result["errors"], result)
        self.assertFalse(Document.objects.filter(creator=self.owner, title="note.txt"))


class ReadinessForViewerTests(ReadinessFixtures, NamesTestCase):
    """Coverage counts what a search finds for the person who asks."""

    def test_results_of_a_private_analysis(self):
        reader = User.objects.create_user("reader")
        grant(reader, self.corpus, [P.READ])
        analyzer = Analyzer.objects.create(
            id="tasks.a", task_name="tasks.a", creator=self.user
        )
        analysis = Analysis.objects.create(
            analyzer=analyzer, analyzed_corpus=self.corpus, creator=self.user
        )
        self.embed(self.doc)
        self.embed(self.annotation)
        Annotation.objects.create(
            document=self.doc,
            corpus=self.corpus,
            creator=self.user,
            raw_text="Finding",
            created_by_analysis=analysis,
        )
        for viewer, eligible, state in (
            (self.user, 2, "outstanding"),
            (reader, 1, "ready"),
        ):
            client = APIClient()
            client.force_authenticate(viewer)
            document = client.get(
                f"/api/readiness/documents/{self.doc.pk}/?corpus={self.corpus.pk}"
            ).json()
            page = client.get(f"/api/readiness/corpuses/{self.corpus.pk}/").json()
            for answer in (document, page["documents"][0]):
                with self.subTest(viewer=viewer.username):
                    self.assertEqual(
                        answer["coverage"]["annotations"]["eligible"], eligible
                    )
                    self.assertEqual(answer["state"], state)

    def test_a_document_that_was_parsed_meanwhile(self):
        """The repair waits for its lock, and the answer is about what it found."""
        Document.objects.filter(pk=self.doc.pk).update(
            processing_status=DocumentProcessingStatus.PROCESSING
        )

        def repair(*args, **kwargs):
            Document.objects.filter(pk=self.doc.pk).update(
                processing_status=DocumentProcessingStatus.COMPLETED
            )

        self.embed(self.doc)
        self.embed(self.annotation)
        client = APIClient()
        client.force_authenticate(self.user)
        with patch(
            "opencontractserver.documents.readiness_views.request_repair", repair
        ):
            answer = client.post(f"/api/readiness/documents/{self.doc.pk}/")
        self.assertEqual((answer.status_code, answer.json()["state"]), (202, "ready"))

"""A fork of a corpus is behind the ethical walls of its source."""

from unittest.mock import patch

from django.core.files.base import ContentFile
from walls import barriers
from walls.models import Wall

from opencontractserver.annotations.models import AnnotationLabel, LabelSet, Note
from opencontractserver.conversations.models import Conversation
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import CorpusDocumentService, CorpusService
from opencontractserver.documents.models import Document
from opencontractserver.shared.services.authorization.ethical_walls import copy_walls
from opencontractserver.tasks.export_tasks_v2 import build_corpus_v2_zip
from opencontractserver.tasks.fork_tasks import fork_corpus
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.permissioning.test_ethical_walls import (
    EthicalWallCase,
    enforced,
)
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user


@enforced
class WallsAroundForksTests(EthicalWallCase):
    """``colleague`` forks the matter and shares the fork with ``conflicted``."""

    def fork(self, meanwhile=lambda: None, before=lambda shell: None) -> Corpus:
        shell = CorpusService.create_fork(self.colleague, self.matter)
        before(shell)

        def export(**kwargs):
            archive = build_corpus_v2_zip(**kwargs)
            meanwhile()
            return archive

        with patch("opencontractserver.tasks.fork_tasks.build_corpus_v2_zip", export):
            ignored: list = [[], "", [], [], []]
            args = [str(shell.pk), *ignored, str(self.colleague.pk)]
            self.assertEqual(fork_corpus.apply(args=args).get(), shell.pk)
        for user in (self.conflicted, self.stranger):
            set_permissions_for_obj_to_user(user, shell, [P.CRUD])
        return Corpus.objects.get(pk=shell.pk)

    def copy_in(self, fork: Corpus) -> Document:
        (copy,) = fork._get_active_documents()
        return copy

    def listed(self, user, fork: Corpus) -> set[str]:
        """The documents of the fork that its READ opens to ``user``."""
        shown = CorpusDocumentService.get_corpus_documents(user, fork)
        return {str(title) for title in shown.values_list("title", flat=True)}

    def test_without_a_wall_a_fork_is_shared_like_any_corpus(self):
        fork = self.fork()
        self.assert_reach(self.conflicted, fork, True)
        self.assert_reach(self.conflicted, fork, True, P.UPDATE)

    def test_a_screen_goes_around_the_fork(self):
        wall = barriers.screen("Acme", parties=[self.conflicted], objects=[self.matter])
        fork = self.fork()
        copy = self.copy_in(fork)
        set_permissions_for_obj_to_user(self.conflicted, copy, [P.READ])
        note = Note.objects.create(
            title="n", creator=self.conflicted, document=copy, corpus=fork
        )
        chat = Conversation.objects.create(
            title="c", creator=self.conflicted, chat_with_corpus=fork
        )
        for row in (fork, copy, note, chat):
            with self.subTest(type(row).__name__):
                self.assert_reach(self.conflicted, row, False)
        for user in (self.colleague, self.stranger):
            self.assert_reach(user, fork, True)
            self.assertEqual(self.listed(user, fork), {copy.title})
        # It is the same wall, so lifting it opens both.
        wall.delete()
        self.assert_reach(self.conflicted, fork, True)

    def test_a_restricted_wall_goes_around_the_fork(self):
        barriers.restrict(
            "Deal team", parties=[self.owner, self.colleague], objects=[self.matter]
        )
        fork = self.fork()
        self.assert_reach(self.colleague, fork, True)
        for user in (self.conflicted, self.stranger):
            self.assert_reach(user, fork, False)

    def test_a_wall_around_one_document_goes_around_its_copy(self):
        barriers.screen("Memo", parties=[self.conflicted], objects=[self.document])
        other = Document.objects.create(title="Open", creator=self.owner)
        self.matter.add_document(document=other, user=self.owner)
        fork = self.fork()
        self.assert_reach(self.conflicted, fork, True)
        self.assertEqual(self.listed(self.conflicted, fork), {"[FORK] Open"})
        self.assertEqual(
            self.listed(self.stranger, fork), {"[FORK] Open", "[FORK] Complaint"}
        )

    def test_the_fork_leaves_no_other_copies(self):
        """The import makes one that belongs to no corpus, where no wall reaches it."""
        self.document.txt_extract_file.save("complaint.txt", ContentFile(b"They knew"))
        barriers.screen("Acme", parties=[self.conflicted], objects=[self.matter])
        before = set(Document.objects.values_list("pk", flat=True))
        fork = self.fork()
        made = Document.objects.exclude(pk__in=before)
        self.assertEqual(list(made), [self.copy_in(fork)])
        copy = made.get()
        self.assertEqual(copy.source_document, self.document)
        self.assertEqual(copy.txt_extract_file.read(), b"They knew")
        set_permissions_for_obj_to_user(self.conflicted, copy, [P.READ])
        self.assertFalse(copy.user_can(self.conflicted, P.READ))

    def test_a_document_that_is_added_meanwhile_keeps_its_original(self):
        """The original is in no corpus either, but the fork did not make it."""
        Document.objects.filter(pk=self.document.pk).update(pdf_file_hash="a1")
        self.document.txt_extract_file.save("complaint.txt", ContentFile(b"They knew"))
        # The others look like the document of the source, by the title or the content.
        evidence, alike, same = (
            Document.objects.create(
                title=title,
                creator=creator,
                pdf_file_hash=content,
                txt_extract_file=ContentFile(title.encode(), name=f"{title}.txt"),
            )
            for title, creator, content in (
                ("Evidence", self.owner, None),
                ("Complaint", self.colleague, None),
                ("Mine", self.colleague, "a1"),
            )
        )
        added = (evidence, alike, same)
        barriers.hold(
            "Hold", objects=[evidence], permissions=["documents.remove_document"]
        )

        def add(shell):
            for document in added:
                shell.add_document(document=document, user=self.colleague)

        with self.captureOnCommitCallbacks(execute=True):
            fork = self.fork(before=add)
        for document in added:
            stored = Document.objects.get(pk=document.pk)
            self.assertEqual(
                stored.txt_extract_file.read(), str(document.title).encode()
            )
        contents = {
            document.title: document.txt_extract_file.read()
            for document in fork._get_active_documents()
        }
        self.assertEqual(
            contents,
            {
                "[FORK] Complaint": b"They knew",
                "Evidence": b"Evidence",
                "Complaint": b"Complaint",
                "Mine": b"Mine",
            },
        )

    def test_a_document_without_a_title_or_a_hash(self):
        Document.objects.filter(pk=self.document.pk).update(
            title=None, pdf_file_hash=None
        )
        barriers.screen("Memo", parties=[self.conflicted], objects=[self.document])
        fork = self.fork()
        self.assertEqual(self.listed(self.conflicted, fork), set())
        self.assertEqual(len(self.listed(self.stranger, fork)), 1)

    def test_a_document_gets_another_title_while_the_fork_is_made(self):
        """Without a hash, nothing else shows what the copy was made from."""
        Document.objects.filter(pk=self.document.pk).update(pdf_file_hash=None)

        def rename():
            Document.objects.filter(pk=self.document.pk).update(title="Renamed")
            barriers.screen("Memo", parties=[self.conflicted], objects=[self.document])

        fork = self.fork(rename)
        self.assertEqual(self.listed(self.conflicted, fork), set())
        self.assertEqual(self.listed(self.stranger, fork), {"[FORK] Complaint"})

    def test_documents_swap_their_titles_while_the_fork_is_made(self):
        """The files of a copy come from its original, like its walls."""
        secret = self.document
        plain, _, _ = self.matter.add_document(
            document=Document.objects.create(title="Open", creator=self.owner),
            user=self.owner,
        )
        for document, text in ((secret, b"They knew"), (plain, b"Hello")):
            document.txt_extract_file.save("text.txt", ContentFile(text))
        Document.objects.filter(pk__in=[secret.pk, plain.pk]).update(pdf_file_hash=None)
        barriers.screen("Memo", parties=[self.conflicted], objects=[secret])

        def swap():
            for document, title in ((secret, "Open"), (plain, "Complaint")):
                Document.objects.filter(pk=document.pk).update(title=title)

        with self.captureOnCommitCallbacks(execute=True):
            fork = self.fork(swap)
        shown = CorpusDocumentService.get_corpus_documents(self.conflicted, fork)
        (copy,) = shown
        self.assertEqual(copy.title, "[FORK] Open")
        self.assertEqual(copy.source_document, plain)
        self.assertEqual(copy.txt_extract_file.read(), b"Hello")

    def test_a_wall_goes_up_just_before_the_fork_can_be_seen(self):
        def copy_and_screen(model, copies):
            copy_walls(model, copies)
            if not Wall.objects.exists():
                barriers.screen(
                    "Late", parties=[self.conflicted], objects=[self.matter]
                )

        with patch("opencontractserver.tasks.fork_tasks.copy_walls", copy_and_screen):
            fork = self.fork()
        self.assert_reach(self.conflicted, fork, False)

    def test_the_metadata_of_a_document_that_was_added_meanwhile(self):
        """The import only updates those of a document with the same key and content."""
        meta = {"canonical_key": "usc-1"}
        Document.objects.filter(pk=self.document.pk).update(custom_meta=meta)
        mine = Document.objects.create(
            title="Mine", creator=self.colleague, custom_meta={**meta, "note": "x"}
        )
        mine.txt_extract_file.save("mine.txt", ContentFile(b"Mine"))
        with self.captureOnCommitCallbacks(execute=True):
            self.fork(
                before=lambda shell: shell.add_document(
                    document=mine, user=self.colleague
                )
            )
        mine.refresh_from_db()
        self.assertEqual(mine.txt_extract_file.read(), b"Mine")

    def test_documents_that_the_import_takes_for_versions_of_one(self):
        """The second one replaces the first, and has a wall of its own."""
        for title in ("First", "Second"):
            document = Document.objects.create(
                title=title, creator=self.owner, custom_meta={"canonical_key": "usc-1"}
            )
            second, _, _ = self.matter.add_document(document=document, user=self.owner)
        barriers.screen("Second", parties=[self.conflicted], objects=[second])
        fork = self.fork()
        self.assertNotIn("[FORK] Second", self.listed(self.conflicted, fork))
        self.assertIn("[FORK] Second", self.listed(self.stranger, fork))

    def test_a_document_whose_annotations_cannot_be_imported(self):
        """The import goes on without them, and the document is in the fork."""
        barriers.screen("Memo", parties=[self.conflicted], objects=[self.document])
        before = set(Document.objects.values_list("pk", flat=True))
        with patch(
            "opencontractserver.tasks.import_tasks_v2.import_doc_annotations",
            side_effect=ValueError("Unreadable"),
        ):
            fork = self.fork()
        self.assertEqual(self.listed(self.conflicted, fork), set())
        self.assertEqual(self.listed(self.stranger, fork), {"[FORK] Complaint"})
        made = Document.objects.exclude(pk__in=before)
        self.assertEqual(list(made), [self.copy_in(fork)])

    def test_a_wall_around_the_corpus_that_names_its_documents(self):
        barriers.screen(
            "Contents",
            parties=[self.conflicted],
            objects=[self.matter],
            permissions=["documents.read_document"],
        )
        fork = self.fork()
        self.assert_reach(self.conflicted, fork, True)
        self.assertEqual(self.listed(self.conflicted, fork), set())

    def test_a_wall_goes_up_around_one_document_while_the_fork_is_made(self):
        def screen():
            barriers.screen("Late", parties=[self.conflicted], objects=[self.document])

        self.assertEqual(self.listed(self.conflicted, self.fork(screen)), set())

    def test_walls_around_a_thread_and_around_the_labels(self):
        labels = LabelSet.objects.create(title="Findings", creator=self.owner)
        for text in ("Bribe", "Rent"):
            labels.annotation_labels.add(
                AnnotationLabel.objects.create(
                    text=text, label_type="TOKEN_LABEL", creator=self.owner
                )
            )
        self.matter.label_set = labels
        self.matter.save()
        threads = [
            Conversation.objects.create(
                title=title,
                creator=self.owner,
                chat_with_corpus=self.matter,
                conversation_type="thread",
            )
            for title in ("Bribe", "Schedule")
        ]
        barriers.screen("Acme", parties=[self.conflicted], objects=[threads[0], labels])
        fork = self.fork()
        self.assert_reach(self.conflicted, fork, True)
        titles = ("Bribe", "Schedule")
        copies = Conversation.objects.filter(chat_with_corpus=fork, title__in=titles)
        self.assertEqual(copies.count(), 2)
        shown = copies.filter(
            pk__in=Conversation.objects.visible_to_user(self.conflicted)
        )
        self.assertEqual([thread.title for thread in shown], ["Schedule"])
        assert fork.label_set is not None and fork.label_set != labels
        self.assertFalse(fork.label_set.user_can(self.conflicted, P.READ))
        self.assertTrue(fork.label_set.user_can(self.stranger, P.READ))

    def test_a_wall_around_a_single_label(self):
        labels = LabelSet.objects.create(title="Findings", creator=self.owner)
        for text in ("Bribe", "Rent"):
            labels.annotation_labels.add(
                AnnotationLabel.objects.create(
                    text=text, label_type="TOKEN_LABEL", creator=self.owner
                )
            )
        self.matter.label_set = labels
        self.matter.save()
        bribe = labels.annotation_labels.get(text="Bribe")
        barriers.screen("Acme", parties=[self.conflicted], objects=[bribe])
        copied = self.fork().label_set
        assert copied is not None and copied != labels
        around = {
            label.text: Wall.objects.protecting(label).exists()
            for label in copied.annotation_labels.all()
        }
        self.assertEqual((around["Bribe"], around["Rent"]), (True, False))

    def test_a_thread_about_a_document_without_a_hash(self):
        """The copy is about the copy of the document, and not about the corpus alone."""
        Document.objects.filter(pk=self.document.pk).update(pdf_file_hash=None)
        for corpus in (self.matter, None):
            Conversation.objects.create(
                title="About the complaint",
                creator=self.owner,
                chat_with_corpus=corpus,
                chat_with_document=self.document,
                conversation_type="thread",
                is_public=True,
            )
        before = set(Conversation.objects.values_list("pk", flat=True))
        barriers.screen("Memo", parties=[self.conflicted], objects=[self.document])
        fork = self.fork()
        for user in (self.conflicted, self.stranger):
            set_permissions_for_obj_to_user(user, self.copy_in(fork), [P.READ])
        made = Conversation.objects.exclude(pk__in=before)
        made = made.filter(title="About the complaint")
        self.assertEqual(made.count(), 2)
        for thread in made:
            self.assertEqual(thread.chat_with_document, self.copy_in(fork))
            self.assertFalse(thread.is_public)
            self.assertFalse(thread.user_can(self.conflicted, P.READ))
            self.assertTrue(thread.user_can(self.stranger, P.READ))

    def test_a_wall_goes_up_while_the_fork_is_made(self):
        def screen():
            barriers.screen("Late", parties=[self.conflicted], objects=[self.matter])

        self.assert_reach(self.conflicted, self.fork(screen), False)

    def test_the_source_is_deleted_while_the_fork_is_made(self):
        barriers.screen("Acme", parties=[self.conflicted], objects=[self.matter])
        barriers.screen("Memo", parties=[self.stranger], objects=[self.document])

        def delete():
            Corpus.objects.get(pk=self.matter.pk).delete()

        fork = self.fork(delete)
        self.assert_reach(self.conflicted, fork, False)
        self.assert_reach(self.stranger, fork, True)
        self.assertEqual(self.listed(self.stranger, fork), set())

    def test_a_legal_hold_stays_with_the_original(self):
        """Whoever works on a copy may change it. The evidence is the source."""
        frozen = ["corpuses.update_corpus", "corpuses.remove_corpus"]
        barriers.hold("Hold", objects=[self.matter], permissions=frozen)
        fork = self.fork()
        self.assertFalse(self.matter.user_can(self.owner, P.UPDATE))
        self.assertTrue(fork.user_can(self.colleague, P.UPDATE))
        self.assertTrue(CorpusService.delete_corpus(self.colleague, fork).ok)

    def test_a_wall_that_takes_reading_and_more_is_copied(self):
        for number, (named, copied) in enumerate(
            (
                (["corpuses.read_corpus", "corpuses.update_corpus"], True),
                (["corpuses.update_corpus"], False),
                ([], True),
            )
        ):
            with self.subTest(named=named):
                source = Corpus.objects.create(title="S", creator=self.owner)
                target = Corpus.objects.create(title="T", creator=self.owner)
                wall = barriers.screen(
                    f"Wall {number}",
                    parties=[self.conflicted],
                    objects=[source],
                    permissions=named,
                )
                copy_walls(Corpus, {source.pk: target.pk})
                around = Wall.objects.protecting(target).filter(pk=wall.pk).exists()
                self.assertEqual(around, copied)

    def test_a_person_behind_the_wall_cannot_fork(self):
        barriers.screen("Acme", parties=[self.conflicted], objects=[self.matter])
        query = "mutation ($id: String!) { forkCorpus(corpusId: $id) { ok } }"
        source = to_global_id("CorpusType", self.matter.pk)
        data = execute_as(self.conflicted, query, id=source)
        self.assertFalse(data["forkCorpus"]["ok"])
        self.assertEqual(Corpus.objects.filter(parent=self.matter).count(), 0)

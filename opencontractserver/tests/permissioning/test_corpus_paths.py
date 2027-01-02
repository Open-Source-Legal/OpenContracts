"""Exercise live membership and historical access through the shared scopes."""

from django.test import TestCase

from opencontractserver.annotations.models import Annotation
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import CorpusService
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.shared.services.authorization import corpuses
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.users.models import User
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user


class CorpusPathScopeTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="path_owner")
        self.reader = User.objects.create_user(username="path_reader")
        self.corpus = Corpus.objects.create(creator=self.owner, title="Membership")
        self.doc = Document.objects.create(creator=self.owner, title="Document")
        self.path = DocumentPath.objects.create(
            creator=self.owner,
            document=self.doc,
            corpus=self.corpus,
            path="/document",
            version_number=1,
        )
        set_permissions_for_obj_to_user(self.reader, self.corpus, [P.READ])

    def test_history_requires_both_grants_and_deleted_documents_stay_hidden(self):
        def documents():
            return corpuses.documents_in_corpus(
                Document.objects.all(),
                self.reader,
                self.corpus.pk,
                include_history=True,
            )

        def paths(history=False):
            return corpuses.readable_paths(self.reader, self.corpus.pk, history=history)

        scoped = Document.objects.visible_to_user(
            self.reader, corpus_id=self.corpus.pk, with_doc_label_annotations=True
        )
        self.assertEqual(list(scoped), [self.doc])
        self.assertEqual(paths().get(), self.path)
        self.assertFalse(paths(history=True).exists())
        DocumentPath.objects.filter(pk=self.path.pk).update(is_current=False)
        self.assertFalse(paths().exists())
        self.assertFalse(documents().exists())

        set_permissions_for_obj_to_user(self.reader, self.doc, [P.READ])
        self.assertEqual(documents().get(), self.doc)
        self.assertEqual(paths(history=True).get(), self.path)
        self.assertFalse(
            Document.objects.visible_to_user(
                self.reader, corpus_id=self.corpus.pk
            ).exists()
        )
        set_permissions_for_obj_to_user(self.reader, self.corpus, [])
        self.assertFalse(documents().exists())
        self.assertFalse(paths(history=True).exists())
        set_permissions_for_obj_to_user(self.reader, self.corpus, [P.READ])
        DocumentPath.objects.filter(pk=self.path.pk).update(is_deleted=True)
        self.assertFalse(documents().exists())

    def test_deletion_hides_only_rows_with_a_path_in_that_corpus(self):
        def visible():
            return corpuses.without_deleted_documents(Annotation.objects.all())

        member = Annotation.objects.create(
            document=self.doc, corpus=self.corpus, creator=self.owner
        )
        standalone = Annotation.objects.create(document=self.doc, creator=self.owner)
        self.assertCountEqual(visible(), [member, standalone])
        DocumentPath.objects.filter(pk=self.path.pk).update(is_deleted=True)
        self.assertEqual(list(visible()), [standalone])
        DocumentPath.objects.filter(pk=self.path.pk).update(is_deleted=False)
        self.assertCountEqual(visible(), [member, standalone])

    def test_corpus_read_does_not_grant_access_to_the_moderator_directory(self):
        self.assertTrue(CorpusService.can_view_moderators(self.owner, self.corpus))
        self.assertFalse(CorpusService.can_view_moderators(self.reader, self.corpus))

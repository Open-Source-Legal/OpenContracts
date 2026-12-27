"""Deleting several documents at once takes what deleting one of them takes."""

from unittest.mock import patch

from walls import barriers

from opencontractserver.documents.document_service import DocumentService
from opencontractserver.documents.models import Document
from opencontractserver.tests.helpers import execute_as
from opencontractserver.tests.permissioning.test_ethical_walls import (
    EthicalWallCase,
    enforced,
)
from opencontractserver.types.enums import PermissionTypes as P
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

DELETE_ONE = """
    mutation ($id: String!) { deleteDocument(id: $id) { ok message } }
"""
DELETE = """
    mutation ($ids: [String]!) {
        deleteMultipleDocuments(documentIdsToDelete: $ids) { ok message }
    }
"""


@enforced
class BulkDeleteTests(EthicalWallCase):
    def setUp(self):
        # Not filed in a corpus: a filed document is kept.
        self.drafts = [
            Document.objects.create(title=title, creator=self.owner)
            for title in ("Draft A", "Draft B")
        ]

    def delete(self, user, *documents):
        ids = [to_global_id("DocumentType", d.pk) for d in documents or self.drafts]
        return execute_as(user, DELETE, ids=ids)["deleteMultipleDocuments"]

    def delete_one(self, user, document):
        document_id = to_global_id("DocumentType", document.pk)
        return execute_as(user, DELETE_ONE, id=document_id)["deleteDocument"]

    def left(self) -> set[str]:
        pks = [d.pk for d in self.drafts]
        return set(Document.objects.filter(pk__in=pks).values_list("title", flat=True))

    def test_the_author_deletes_their_documents(self):
        self.assertEqual(self.delete(self.owner), {"ok": True, "message": "Success"})
        self.assertEqual(self.left(), set())

    def test_repeating_an_id_is_not_a_failure(self):
        first = self.drafts[0]
        self.assertTrue(self.delete(self.owner, first, first)["ok"])

    def test_a_walled_author_deletes_nothing(self):
        barriers.screen("Acme", parties=[self.owner], objects=[self.drafts[0]])
        result = self.delete(self.owner)
        self.assertFalse(result["ok"])
        self.assertIn("Deleted 1 of 2 documents", result["message"])
        self.assertEqual(self.left(), {"Draft A"})

    def test_a_legal_hold_stops_the_author(self):
        barriers.hold(
            "Litigation hold",
            objects=[self.drafts[0]],
            permissions=["documents.remove_document"],
        )
        self.assertFalse(self.delete(self.owner)["ok"])
        self.assertEqual(self.left(), {"Draft A"})

    def test_a_lock_held_by_someone_else_stops_the_author(self):
        Document.objects.filter(pk=self.drafts[0].pk).update(user_lock=self.colleague)
        self.assertFalse(self.delete(self.owner)["ok"])
        self.assertEqual(self.left(), {"Draft A"})
        Document.objects.filter(pk=self.drafts[0].pk).update(user_lock=self.owner)
        self.assertTrue(self.delete(self.owner, self.drafts[0])["ok"])

    def test_a_filed_document_stays_and_the_others_go(self):
        filed = [self.document]
        trashed, _, _ = self.matter.add_document(
            document=Document.objects.create(title="Old", creator=self.owner),
            user=self.owner,
        )
        self.matter.remove_document(document=trashed, user=self.owner)
        filed.append(trashed)
        result = self.delete(self.owner, *self.drafts, *filed)
        self.assertFalse(result["ok"])
        self.assertIn("Deleted 2 of 4 documents", result["message"])
        self.assertNotIn(self.matter.title, result["message"])
        self.assertEqual(self.left(), set())
        for document in filed:
            self.assertTrue(Document.objects.filter(pk=document.pk).exists())

    def test_a_document_stays_with_a_later_version_that_must(self):
        """Deleting a document deletes the versions made from it."""
        first, other = self.drafts
        second = Document.objects.create(title="v2", creator=self.owner, parent=first)
        third = Document.objects.create(title="v3", creator=self.owner, parent=second)
        hold = barriers.hold(
            "Litigation hold",
            objects=[third],
            permissions=["documents.remove_document"],
        )
        result = self.delete(self.owner)
        self.assertIn("Deleted 1 of 2 documents", result["message"])
        self.assertEqual(self.left(), {first.title})
        self.assertTrue(Document.objects.filter(pk=third.pk).exists())
        hold.delete()
        self.assertTrue(self.delete(self.owner, first)["ok"])
        self.assertFalse(Document.objects.filter(pk=third.pk).exists())

    def test_a_single_document_stays_for_the_same_reasons(self):
        """``deleteDocument`` destroyed held versions and emptied corpus paths."""
        first, other = self.drafts
        later = Document.objects.create(title="v2", creator=self.owner, parent=first)
        hold = barriers.hold(
            "Litigation hold",
            objects=[later],
            permissions=["documents.remove_document"],
        )
        for document in (first, self.document):
            with (
                self.subTest(document=document.title),
                self.assertRaisesMessage(AssertionError, "cannot be deleted"),
            ):
                self.delete_one(self.owner, document)
            self.assertTrue(Document.objects.filter(pk=document.pk).exists())
        self.assertTrue(Document.objects.filter(pk=later.pk).exists())
        self.assertTrue(self.delete_one(self.owner, other)["ok"])
        hold.delete()
        self.assertTrue(self.delete_one(self.owner, first)["ok"])
        self.assertFalse(Document.objects.filter(pk=later.pk).exists())

    def test_an_unexpected_failure_does_not_repeat_the_exception(self):
        with patch.object(
            DocumentService, "delete_documents", side_effect=RuntimeError("Lease.pdf")
        ):
            result = self.delete(self.owner)
        self.assertFalse(result["ok"])
        self.assertNotIn("Lease.pdf", result["message"])

    def test_a_delete_grant_is_honored_and_a_lesser_one_is_not(self):
        first, second = self.drafts
        set_permissions_for_obj_to_user(self.colleague, first, [P.READ, P.DELETE])
        set_permissions_for_obj_to_user(self.colleague, second, [P.READ, P.UPDATE])
        self.assertFalse(self.delete(self.colleague)["ok"])
        self.assertEqual(self.left(), {"Draft B"})

    def test_a_missing_document_looks_like_a_forbidden_one(self):
        gone = Document.objects.create(title="Gone", creator=self.owner)
        missing = Document(pk=gone.pk)
        gone.delete()
        self.assertEqual(
            self.delete(self.stranger, missing),
            self.delete(self.stranger, self.drafts[0]),
        )

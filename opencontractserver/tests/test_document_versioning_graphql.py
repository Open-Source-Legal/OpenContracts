"""
Tests for document versioning GraphQL API in OpenContracts.

This module tests the GraphQL schema enhancements for versioning UI features.

Tests cover:
1. Version metadata fields (version_number, has_version_history, etc.)
2. Lazy-loaded history fields (version_history, path_history)
3. Permission checks for versioning features
4. Integration with DocumentPath model
"""

from django.contrib.auth import get_user_model
from django.test import TestCase

from config.graphql.schema import schema
from config.graphql.testing import Client
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.documents.versioning import import_document
from opencontractserver.tests.document_history import (
    delete_document,
    move_document,
    restore_document,
)
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.ids import to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

User = get_user_model()


class TestVersionMetadataFields(TestCase):
    """Test GraphQL queries for version metadata fields."""

    def setUp(self):
        """Create test data for each test."""
        self.graphene_client = Client(schema)

        self.user = User.objects.create_user(
            username="version_tester",
            password="testpass123",
            email="version@test.com",
        )

        self.corpus = Corpus.objects.create(
            title="Version Test Corpus",
            creator=self.user,
            is_public=True,
        )

        # Create document with version history
        content_v1 = b"Version 1 content"
        content_v2 = b"Version 2 content"

        self.doc_v1, _, self.path_v1 = import_document(
            corpus=self.corpus,
            path="/test_doc.pdf",
            content=content_v1,
            user=self.user,
            title="Test Document v1",
        )

        self.doc_v2, _, self.path_v2 = import_document(
            corpus=self.corpus,
            path="/test_doc.pdf",
            content=content_v2,
            user=self.user,
            title="Test Document v2",
        )

        # Create a simple document without history
        self.simple_doc, _, self.simple_path = import_document(
            corpus=self.corpus,
            path="/simple_doc.pdf",
            content=b"Simple content",
            user=self.user,
            title="Simple Document",
        )

    def test_version_number_field(self):
        """Test that version_number correctly returns DocumentPath version."""
        corpus_id = to_global_id("CorpusType", self.corpus.id)
        doc_id = to_global_id("DocumentType", self.doc_v2.id)

        query = f"""
            query {{
                document(id: "{doc_id}") {{
                    id
                    title
                    versionNumber(corpusId: "{corpus_id}")
                }}
            }}
        """

        result = self.graphene_client.execute(
            query, context_value=type("Request", (), {"user": self.user})()
        )

        self.assertIsNone(result.get("errors"))
        self.assertEqual(result["data"]["document"]["versionNumber"], 2)

    def test_version_number_for_simple_document(self):
        """Test version_number returns 1 for new document."""
        corpus_id = to_global_id("CorpusType", self.corpus.id)
        doc_id = to_global_id("DocumentType", self.simple_doc.id)

        query = f"""
            query {{
                document(id: "{doc_id}") {{
                    id
                    versionNumber(corpusId: "{corpus_id}")
                }}
            }}
        """

        result = self.graphene_client.execute(
            query, context_value=type("Request", (), {"user": self.user})()
        )

        self.assertIsNone(result.get("errors"))
        self.assertEqual(result["data"]["document"]["versionNumber"], 1)

    def test_has_version_history_true(self):
        """Test has_version_history returns True for document with parent."""
        doc_id = to_global_id("DocumentType", self.doc_v2.id)

        query = f"""
            query {{
                document(id: "{doc_id}") {{
                    id
                    hasVersionHistory
                }}
            }}
        """

        result = self.graphene_client.execute(
            query, context_value=type("Request", (), {"user": self.user})()
        )

        self.assertIsNone(result.get("errors"))
        self.assertTrue(result["data"]["document"]["hasVersionHistory"])

    def test_has_version_history_false(self):
        """Test has_version_history returns False for document without parent."""
        doc_id = to_global_id("DocumentType", self.simple_doc.id)

        query = f"""
            query {{
                document(id: "{doc_id}") {{
                    id
                    hasVersionHistory
                }}
            }}
        """

        result = self.graphene_client.execute(
            query, context_value=type("Request", (), {"user": self.user})()
        )

        self.assertIsNone(result.get("errors"))
        self.assertFalse(result["data"]["document"]["hasVersionHistory"])

    def test_version_count(self):
        """Test version_count returns total versions in tree."""
        doc_id = to_global_id("DocumentType", self.doc_v2.id)

        query = f"""
            query {{
                document(id: "{doc_id}") {{
                    id
                    versionCount
                }}
            }}
        """

        result = self.graphene_client.execute(
            query, context_value=type("Request", (), {"user": self.user})()
        )

        self.assertIsNone(result.get("errors"))
        self.assertEqual(result["data"]["document"]["versionCount"], 2)

    def test_version_count_single_version(self):
        """Test version_count returns 1 for single version document."""
        doc_id = to_global_id("DocumentType", self.simple_doc.id)

        query = f"""
            query {{
                document(id: "{doc_id}") {{
                    id
                    versionCount
                }}
            }}
        """

        result = self.graphene_client.execute(
            query, context_value=type("Request", (), {"user": self.user})()
        )

        self.assertIsNone(result.get("errors"))
        self.assertEqual(result["data"]["document"]["versionCount"], 1)

    def test_is_latest_version_true(self):
        """Test is_latest_version returns True for current document."""
        doc_id = to_global_id("DocumentType", self.doc_v2.id)

        query = f"""
            query {{
                document(id: "{doc_id}") {{
                    id
                    isLatestVersion
                }}
            }}
        """

        result = self.graphene_client.execute(
            query, context_value=type("Request", (), {"user": self.user})()
        )

        self.assertIsNone(result.get("errors"))
        self.assertTrue(result["data"]["document"]["isLatestVersion"])

    def test_is_latest_version_false(self):
        """Test is_latest_version returns False for old version."""
        # Refresh v1 to get updated is_current flag
        self.doc_v1.refresh_from_db()
        doc_id = to_global_id("DocumentType", self.doc_v1.id)

        query = f"""
            query {{
                document(id: "{doc_id}") {{
                    id
                    isLatestVersion
                }}
            }}
        """

        result = self.graphene_client.execute(
            query, context_value=type("Request", (), {"user": self.user})()
        )

        self.assertIsNone(result.get("errors"))
        self.assertFalse(result["data"]["document"]["isLatestVersion"])

    def test_last_modified_field(self):
        """Test last_modified returns DocumentPath created timestamp."""
        corpus_id = to_global_id("CorpusType", self.corpus.id)
        doc_id = to_global_id("DocumentType", self.doc_v2.id)

        query = f"""
            query {{
                document(id: "{doc_id}") {{
                    id
                    lastModified(corpusId: "{corpus_id}")
                }}
            }}
        """

        result = self.graphene_client.execute(
            query, context_value=type("Request", (), {"user": self.user})()
        )

        self.assertIsNone(result.get("errors"))
        # Just verify it returns a timestamp
        self.assertIsNotNone(result["data"]["document"]["lastModified"])


class TestVersionHistoryLazyLoading(TestCase):
    """Test lazy-loaded version history field."""

    def setUp(self):
        """Create test data with version history."""
        self.graphene_client = Client(schema)

        self.user = User.objects.create_user(
            username="history_tester",
            password="testpass123",
            email="history@test.com",
        )

        self.corpus = Corpus.objects.create(
            title="History Test Corpus",
            creator=self.user,
            is_public=True,
        )

        # Create document with 3 versions
        self.doc_v1, _, _ = import_document(
            corpus=self.corpus,
            path="/versioned.pdf",
            content=b"Version 1",
            user=self.user,
            title="Doc v1",
        )

        self.doc_v2, _, _ = import_document(
            corpus=self.corpus,
            path="/versioned.pdf",
            content=b"Version 2",
            user=self.user,
            title="Doc v2",
        )

        self.doc_v3, _, _ = import_document(
            corpus=self.corpus,
            path="/versioned.pdf",
            content=b"Version 3",
            user=self.user,
            title="Doc v3",
        )

    def test_version_history_returns_all_versions(self):
        """Test version_history returns complete history."""
        doc_id = to_global_id("DocumentType", self.doc_v3.id)

        query = f"""
            query {{
                document(id: "{doc_id}") {{
                    id
                    versionHistory {{
                        versions {{
                            id
                            versionNumber
                            changeType
                            hash
                            createdBy {{
                                username
                            }}
                        }}
                        currentVersion {{
                            id
                            versionNumber
                        }}
                    }}
                }}
            }}
        """

        result = self.graphene_client.execute(
            query, context_value=type("Request", (), {"user": self.user})()
        )

        self.assertIsNone(result.get("errors"))
        history = result["data"]["document"]["versionHistory"]

        # Should have 3 versions
        self.assertEqual(len(history["versions"]), 3)

        # Verify version numbers
        version_numbers = [v["versionNumber"] for v in history["versions"]]
        self.assertEqual(version_numbers, [1, 2, 3])

        # First version should have INITIAL change type
        self.assertEqual(history["versions"][0]["changeType"], "INITIAL")

        # Others should have CONTENT_UPDATE
        self.assertEqual(history["versions"][1]["changeType"], "CONTENT_UPDATE")
        self.assertEqual(history["versions"][2]["changeType"], "CONTENT_UPDATE")

        # Current version should be v3
        expected_current_id = to_global_id("DocumentType", self.doc_v3.id)
        self.assertEqual(history["currentVersion"]["id"], expected_current_id)
        self.assertEqual(history["currentVersion"]["versionNumber"], 3)

    def test_version_history_includes_creator_info(self):
        """Test version_history includes user info for each version."""
        doc_id = to_global_id("DocumentType", self.doc_v3.id)

        query = f"""
            query {{
                document(id: "{doc_id}") {{
                    versionHistory {{
                        versions {{
                            createdBy {{
                                username
                            }}
                        }}
                    }}
                }}
            }}
        """

        result = self.graphene_client.execute(
            query, context_value=type("Request", (), {"user": self.user})()
        )

        self.assertIsNone(result.get("errors"))
        versions = result["data"]["document"]["versionHistory"]["versions"]

        for version in versions:
            self.assertEqual(version["createdBy"]["username"], "history_tester")


class TestPathHistoryLazyLoading(TestCase):
    """Test lazy-loaded path history field."""

    def setUp(self):
        """Create test data with path history."""
        self.graphene_client = Client(schema)

        self.user = User.objects.create_user(
            username="path_tester",
            password="testpass123",
            email="path@test.com",
        )

        self.corpus = Corpus.objects.create(
            title="Path Test Corpus",
            creator=self.user,
            is_public=True,
        )

        # Create document with path history
        self.doc, _, path1 = import_document(
            corpus=self.corpus,
            path="/original.pdf",
            content=b"Test content",
            user=self.user,
            title="Test Doc",
        )

        # Move it
        move_document(
            corpus=self.corpus,
            old_path="/original.pdf",
            new_path="/moved.pdf",
            user=self.user,
        )

        # Delete it
        delete_document(corpus=self.corpus, path="/moved.pdf", user=self.user)

        # Restore it
        self.current_path = restore_document(
            corpus=self.corpus, path="/moved.pdf", user=self.user
        )

    def test_path_history_returns_all_events(self):
        """Test path_history returns all lifecycle events."""
        corpus_id = to_global_id("CorpusType", self.corpus.id)
        doc_id = to_global_id("DocumentType", self.doc.id)

        query = f"""
            query {{
                document(id: "{doc_id}") {{
                    pathHistory(corpusId: "{corpus_id}") {{
                        events {{
                            id
                            action
                            path
                            versionNumber
                            user {{
                                username
                            }}
                        }}
                        currentPath
                        originalPath
                        moveCount
                    }}
                }}
            }}
        """

        result = self.graphene_client.execute(
            query, context_value=type("Request", (), {"user": self.user})()
        )

        self.assertIsNone(result.get("errors"))
        path_history = result["data"]["document"]["pathHistory"]

        # Should have 4 events: IMPORTED, MOVED, DELETED, RESTORED
        self.assertEqual(len(path_history["events"]), 4)

        # Verify actions
        actions = [e["action"] for e in path_history["events"]]
        self.assertEqual(actions[0], "IMPORTED")
        self.assertEqual(actions[1], "MOVED")
        self.assertEqual(actions[2], "DELETED")
        self.assertEqual(actions[3], "RESTORED")

        # Verify paths
        self.assertEqual(path_history["originalPath"], "/original.pdf")
        self.assertEqual(path_history["currentPath"], "/moved.pdf")

        # Verify move count
        self.assertEqual(path_history["moveCount"], 1)

    def test_path_history_version_unchanged_on_move(self):
        """Test that version number doesn't change on move operations."""
        corpus_id = to_global_id("CorpusType", self.corpus.id)
        doc_id = to_global_id("DocumentType", self.doc.id)

        query = f"""
            query {{
                document(id: "{doc_id}") {{
                    pathHistory(corpusId: "{corpus_id}") {{
                        events {{
                            action
                            versionNumber
                        }}
                    }}
                }}
            }}
        """

        result = self.graphene_client.execute(
            query, context_value=type("Request", (), {"user": self.user})()
        )

        self.assertIsNone(result.get("errors"))
        events = result["data"]["document"]["pathHistory"]["events"]

        # All operations on same version, so version number should be 1
        for event in events:
            self.assertEqual(
                event["versionNumber"],
                1,
                f"{event['action']} should have version 1",
            )


class TestVersioningPermissions(TestCase):
    """Test permission checks for versioning features."""

    def setUp(self):
        """Create test data with permission scenarios."""
        self.graphene_client = Client(schema)

        # Document owner
        self.owner = User.objects.create_user(
            username="doc_owner",
            password="testpass123",
            email="owner@test.com",
        )

        # Another user with no permissions
        self.other_user = User.objects.create_user(
            username="other_user",
            password="testpass123",
            email="other@test.com",
        )

        # User with UPDATE permission
        self.editor = User.objects.create_user(
            username="editor_user",
            password="testpass123",
            email="editor@test.com",
        )

        # Create corpus and document
        self.corpus = Corpus.objects.create(
            title="Permission Test Corpus",
            creator=self.owner,
            is_public=False,
        )

        self.doc, _, _ = import_document(
            corpus=self.corpus,
            path="/test.pdf",
            content=b"Test content",
            user=self.owner,
            title="Test Doc",
        )

        # Grant CRUD permission to owner (document creator)
        set_permissions_for_obj_to_user(
            self.owner,
            self.doc,
            [PermissionTypes.CRUD],
        )
        set_permissions_for_obj_to_user(
            self.owner,
            self.corpus,
            [PermissionTypes.CRUD],
        )

        # Grant UPDATE permission to editor
        set_permissions_for_obj_to_user(
            self.editor,
            self.doc,
            [PermissionTypes.READ, PermissionTypes.UPDATE],
        )
        set_permissions_for_obj_to_user(
            self.editor,
            self.corpus,
            [PermissionTypes.READ, PermissionTypes.UPDATE],
        )

        # Grant only READ permission to other_user
        set_permissions_for_obj_to_user(
            self.other_user,
            self.doc,
            [PermissionTypes.READ],
        )
        set_permissions_for_obj_to_user(
            self.other_user,
            self.corpus,
            [PermissionTypes.READ],
        )

    def test_can_restore_true_for_owner(self):
        """Test can_restore returns True for document owner."""
        corpus_id = to_global_id("CorpusType", self.corpus.id)
        doc_id = to_global_id("DocumentType", self.doc.id)

        query = f"""
            query {{
                document(id: "{doc_id}") {{
                    canRestore(corpusId: "{corpus_id}")
                }}
            }}
        """

        result = self.graphene_client.execute(
            query, context_value=type("Request", (), {"user": self.owner})()
        )

        self.assertIsNone(result.get("errors"))
        self.assertTrue(result["data"]["document"]["canRestore"])

    def test_can_restore_true_for_editor(self):
        """Test can_restore returns True for user with UPDATE permission."""
        corpus_id = to_global_id("CorpusType", self.corpus.id)
        doc_id = to_global_id("DocumentType", self.doc.id)

        query = f"""
            query {{
                document(id: "{doc_id}") {{
                    canRestore(corpusId: "{corpus_id}")
                }}
            }}
        """

        result = self.graphene_client.execute(
            query, context_value=type("Request", (), {"user": self.editor})()
        )

        self.assertIsNone(result.get("errors"))
        self.assertTrue(result["data"]["document"]["canRestore"])

    def test_can_restore_false_for_readonly_user(self):
        """Test can_restore returns False for user with only READ permission."""
        corpus_id = to_global_id("CorpusType", self.corpus.id)
        doc_id = to_global_id("DocumentType", self.doc.id)

        query = f"""
            query {{
                document(id: "{doc_id}") {{
                    canRestore(corpusId: "{corpus_id}")
                }}
            }}
        """

        result = self.graphene_client.execute(
            query, context_value=type("Request", (), {"user": self.other_user})()
        )

        self.assertIsNone(result.get("errors"))
        self.assertFalse(result["data"]["document"]["canRestore"])

    def test_can_view_history_true_for_public_document(self):
        """Test can_view_history returns True for public documents."""
        # Make document public
        self.doc.is_public = True
        self.doc.save()

        doc_id = to_global_id("DocumentType", self.doc.id)

        query = f"""
            query {{
                document(id: "{doc_id}") {{
                    canViewHistory
                }}
            }}
        """

        result = self.graphene_client.execute(
            query, context_value=type("Request", (), {"user": self.other_user})()
        )

        self.assertIsNone(result.get("errors"))
        self.assertTrue(result["data"]["document"]["canViewHistory"])

    def test_can_view_history_true_for_user_with_read_permission(self):
        """Test can_view_history returns True for user with READ permission."""
        doc_id = to_global_id("DocumentType", self.doc.id)

        query = f"""
            query {{
                document(id: "{doc_id}") {{
                    canViewHistory
                }}
            }}
        """

        result = self.graphene_client.execute(
            query, context_value=type("Request", (), {"user": self.other_user})()
        )

        self.assertIsNone(result.get("errors"))
        self.assertTrue(result["data"]["document"]["canViewHistory"])


class TestVersionMetadataIntegration(TestCase):
    """Integration tests for version metadata in document queries."""

    def setUp(self):
        """Create complex test scenario."""
        self.graphene_client = Client(schema)

        self.user = User.objects.create_user(
            username="integration_tester",
            password="testpass123",
            email="integration@test.com",
        )

        self.corpus = Corpus.objects.create(
            title="Integration Test Corpus",
            creator=self.user,
            is_public=True,
        )

        # Create multiple documents with different version states
        self.doc1, _, _ = import_document(
            corpus=self.corpus,
            path="/doc1.pdf",
            content=b"Doc 1 v1",
            user=self.user,
            title="Document 1 v1",
        )

        self.doc1_v2, _, _ = import_document(
            corpus=self.corpus,
            path="/doc1.pdf",
            content=b"Doc 1 v2",
            user=self.user,
            title="Document 1 v2",
        )

        self.doc2, _, _ = import_document(
            corpus=self.corpus,
            path="/doc2.pdf",
            content=b"Doc 2 v1",
            user=self.user,
            title="Document 2",
        )

    def test_query_multiple_documents_with_version_metadata(self):
        """Test querying multiple documents includes version metadata."""
        corpus_id = to_global_id("CorpusType", self.corpus.id)

        # Query both documents and verify version info
        doc1_id = to_global_id("DocumentType", self.doc1_v2.id)
        doc2_id = to_global_id("DocumentType", self.doc2.id)

        query = f"""
            query {{
                doc1: document(id: "{doc1_id}") {{
                    id
                    title
                    versionNumber(corpusId: "{corpus_id}")
                    hasVersionHistory
                    versionCount
                    isLatestVersion
                }}
                doc2: document(id: "{doc2_id}") {{
                    id
                    title
                    versionNumber(corpusId: "{corpus_id}")
                    hasVersionHistory
                    versionCount
                    isLatestVersion
                }}
            }}
        """

        result = self.graphene_client.execute(
            query, context_value=type("Request", (), {"user": self.user})()
        )

        self.assertIsNone(result.get("errors"))

        # Doc1 v2 should show version 2, has history, is current
        doc1_data = result["data"]["doc1"]
        self.assertEqual(doc1_data["versionNumber"], 2)
        self.assertTrue(doc1_data["hasVersionHistory"])
        self.assertEqual(doc1_data["versionCount"], 2)
        self.assertTrue(doc1_data["isLatestVersion"])

        # Doc2 should show version 1, no history, is current
        doc2_data = result["data"]["doc2"]
        self.assertEqual(doc2_data["versionNumber"], 1)
        self.assertFalse(doc2_data["hasVersionHistory"])
        self.assertEqual(doc2_data["versionCount"], 1)
        self.assertTrue(doc2_data["isLatestVersion"])

    def test_version_metadata_with_missing_document_path(self):
        """Test version_number handles missing DocumentPath gracefully."""
        # Create another corpus (doc not in this corpus)
        other_corpus = Corpus.objects.create(
            title="Other Corpus",
            creator=self.user,
            is_public=True,
        )
        other_corpus_id = to_global_id("CorpusType", other_corpus.id)

        doc_id = to_global_id("DocumentType", self.doc2.id)

        # Query version_number for corpus where doc doesn't exist
        query = f"""
            query {{
                document(id: "{doc_id}") {{
                    id
                    versionNumber(corpusId: "{other_corpus_id}")
                }}
            }}
        """

        result = self.graphene_client.execute(
            query, context_value=type("Request", (), {"user": self.user})()
        )

        self.assertIsNone(result.get("errors"))
        # Should return 1 as default
        self.assertEqual(result["data"]["document"]["versionNumber"], 1)


class TestRestoreDeletedDocumentMutation(TestCase):
    """Test RestoreDeletedDocument GraphQL mutation."""

    def setUp(self):
        """Create test data for each test."""
        self.graphene_client = Client(schema)

        self.user = User.objects.create_user(
            username="restore_tester",
            password="testpass123",
            email="restore@test.com",
        )

        self.other_user = User.objects.create_user(
            username="other_user",
            password="testpass123",
            email="other@test.com",
        )

        self.corpus = Corpus.objects.create(
            title="Restore Test Corpus",
            creator=self.user,
            is_public=True,
        )

        # Set permissions
        set_permissions_for_obj_to_user(self.user, self.corpus, [PermissionTypes.CRUD])

        # Create and delete a document
        self.doc, _, self.path = import_document(
            corpus=self.corpus,
            path="/deletable_doc.pdf",
            content=b"Deletable content",
            user=self.user,
            title="Deletable Document",
        )

        set_permissions_for_obj_to_user(self.user, self.doc, [PermissionTypes.CRUD])

        # Delete the document
        self.deleted_path = delete_document(
            corpus=self.corpus, path="/deletable_doc.pdf", user=self.user
        )

    def test_restore_deleted_document_success(self):
        """Test successful restoration of deleted document."""
        doc_id = to_global_id("DocumentType", self.doc.id)
        corpus_id = to_global_id("CorpusType", self.corpus.id)

        mutation = f"""
            mutation {{
                restoreDeletedDocument(documentId: "{doc_id}", corpusId: "{corpus_id}") {{
                    ok
                    message
                    document {{
                        id
                        title
                    }}
                }}
            }}
        """

        result = self.graphene_client.execute(
            mutation, context_value=type("Request", (), {"user": self.user})()
        )

        self.assertIsNone(result.get("errors"))
        self.assertTrue(
            result["data"]["restoreDeletedDocument"]["ok"],
            result["data"]["restoreDeletedDocument"].get("message", ""),
        )
        self.assertIn("restored", result["data"]["restoreDeletedDocument"]["message"])
        self.assertEqual(
            result["data"]["restoreDeletedDocument"]["document"]["title"],
            "Deletable Document",
        )

        # Verify path is no longer deleted
        current_path = DocumentPath.objects.filter(
            document=self.doc, corpus=self.corpus, is_current=True
        ).first()
        assert current_path is not None
        self.assertFalse(current_path.is_deleted)

    def test_restore_not_deleted_document_fails(self):
        """Test that restoring non-deleted document fails."""
        # Create a non-deleted document
        active_doc, _, active_path = import_document(
            corpus=self.corpus,
            path="/active_doc.pdf",
            content=b"Active content",
            user=self.user,
            title="Active Document",
        )
        set_permissions_for_obj_to_user(self.user, active_doc, [PermissionTypes.CRUD])

        doc_id = to_global_id("DocumentType", active_doc.id)
        corpus_id = to_global_id("CorpusType", self.corpus.id)

        mutation = f"""
            mutation {{
                restoreDeletedDocument(documentId: "{doc_id}", corpusId: "{corpus_id}") {{
                    ok
                    message
                }}
            }}
        """

        result = self.graphene_client.execute(
            mutation, context_value=type("Request", (), {"user": self.user})()
        )

        self.assertIsNone(result.get("errors"))
        self.assertFalse(result["data"]["restoreDeletedDocument"]["ok"])
        self.assertIn(
            "not currently in a deleted state",
            result["data"]["restoreDeletedDocument"]["message"],
        )

    def test_restore_without_document_permission_fails(self):
        """Test that user without document permission cannot restore."""
        doc_id = to_global_id("DocumentType", self.doc.id)
        corpus_id = to_global_id("CorpusType", self.corpus.id)

        mutation = f"""
            mutation {{
                restoreDeletedDocument(documentId: "{doc_id}", corpusId: "{corpus_id}") {{
                    ok
                    message
                }}
            }}
        """

        result = self.graphene_client.execute(
            mutation, context_value=type("Request", (), {"user": self.other_user})()
        )

        self.assertIsNone(result.get("errors"))
        self.assertFalse(result["data"]["restoreDeletedDocument"]["ok"])
        self.assertIn("permission", result["data"]["restoreDeletedDocument"]["message"])

    def test_restore_nonexistent_document_fails(self):
        """Test restoring non-existent document fails gracefully."""
        fake_doc_id = to_global_id("DocumentType", 99999)
        corpus_id = to_global_id("CorpusType", self.corpus.id)

        mutation = f"""
            mutation {{
                restoreDeletedDocument(documentId: "{fake_doc_id}", corpusId: "{corpus_id}") {{
                    ok
                    message
                }}
            }}
        """

        result = self.graphene_client.execute(
            mutation, context_value=type("Request", (), {"user": self.user})()
        )

        self.assertIsNone(result.get("errors"))
        self.assertFalse(result["data"]["restoreDeletedDocument"]["ok"])
        self.assertIn("not found", result["data"]["restoreDeletedDocument"]["message"])


class TestRestoreDocumentToVersionMutation(TestCase):
    """Test RestoreDocumentToVersion GraphQL mutation."""

    def setUp(self):
        """Create test data with version history."""
        self.graphene_client = Client(schema)

        self.user = User.objects.create_user(
            username="version_restore_tester",
            password="testpass123",
            email="vrestore@test.com",
        )

        self.other_user = User.objects.create_user(
            username="other_version_user",
            password="testpass123",
            email="otherv@test.com",
        )

        self.corpus = Corpus.objects.create(
            title="Version Restore Test Corpus",
            creator=self.user,
            is_public=True,
        )

        set_permissions_for_obj_to_user(self.user, self.corpus, [PermissionTypes.CRUD])

        # Create document with multiple versions
        self.doc_v1, _, self.path_v1 = import_document(
            corpus=self.corpus,
            path="/versioned_doc.pdf",
            content=b"Version 1 content",
            user=self.user,
            title="Document Version 1",
        )
        set_permissions_for_obj_to_user(self.user, self.doc_v1, [PermissionTypes.CRUD])

        self.doc_v2, _, self.path_v2 = import_document(
            corpus=self.corpus,
            path="/versioned_doc.pdf",
            content=b"Version 2 content",
            user=self.user,
            title="Document Version 2",
        )
        set_permissions_for_obj_to_user(self.user, self.doc_v2, [PermissionTypes.CRUD])

        self.doc_v3, _, self.path_v3 = import_document(
            corpus=self.corpus,
            path="/versioned_doc.pdf",
            content=b"Version 3 content",
            user=self.user,
            title="Document Version 3",
        )
        set_permissions_for_obj_to_user(self.user, self.doc_v3, [PermissionTypes.CRUD])

    def test_restore_to_previous_version_success(self):
        """Test successful restoration to a previous version."""
        # Restore to version 1
        old_version_id = to_global_id("DocumentType", self.doc_v1.id)
        corpus_id = to_global_id("CorpusType", self.corpus.id)

        mutation = f"""
            mutation {{
                restoreDocumentToVersion(documentId: "{old_version_id}", corpusId: "{corpus_id}") {{
                    ok
                    message
                    document {{
                        id
                        title
                        isCurrent
                    }}
                    newVersionNumber
                }}
            }}
        """

        result = self.graphene_client.execute(
            mutation, context_value=type("Request", (), {"user": self.user})()
        )

        self.assertIsNone(result.get("errors"))
        self.assertTrue(
            result["data"]["restoreDocumentToVersion"]["ok"],
            result["data"]["restoreDocumentToVersion"].get("message", ""),
        )
        self.assertEqual(
            result["data"]["restoreDocumentToVersion"]["newVersionNumber"], 4
        )
        self.assertEqual(
            result["data"]["restoreDocumentToVersion"]["document"]["title"],
            "Document Version 1",
        )

        # Verify old current is no longer current
        self.doc_v3.refresh_from_db()
        self.assertFalse(self.doc_v3.is_current)

        # Verify new document is current
        new_current = Document.objects.filter(
            version_tree_id=self.doc_v1.version_tree_id, is_current=True
        ).first()
        assert new_current is not None
        self.assertEqual(new_current.title, "Document Version 1")

    def test_restore_to_current_version_fails(self):
        """Test that restoring to current version fails."""
        current_version_id = to_global_id("DocumentType", self.doc_v3.id)
        corpus_id = to_global_id("CorpusType", self.corpus.id)

        mutation = f"""
            mutation {{
                restoreDocumentToVersion(documentId: "{current_version_id}", corpusId: "{corpus_id}") {{
                    ok
                    message
                }}
            }}
        """

        result = self.graphene_client.execute(
            mutation, context_value=type("Request", (), {"user": self.user})()
        )

        self.assertIsNone(result.get("errors"))
        self.assertFalse(result["data"]["restoreDocumentToVersion"]["ok"])
        self.assertIn(
            "current version", result["data"]["restoreDocumentToVersion"]["message"]
        )

    def test_restore_version_without_permission_fails(self):
        """Test that user without permission cannot restore version."""
        old_version_id = to_global_id("DocumentType", self.doc_v1.id)
        corpus_id = to_global_id("CorpusType", self.corpus.id)

        mutation = f"""
            mutation {{
                restoreDocumentToVersion(documentId: "{old_version_id}", corpusId: "{corpus_id}") {{
                    ok
                    message
                }}
            }}
        """

        result = self.graphene_client.execute(
            mutation, context_value=type("Request", (), {"user": self.other_user})()
        )

        self.assertIsNone(result.get("errors"))
        self.assertFalse(result["data"]["restoreDocumentToVersion"]["ok"])
        self.assertIn(
            "permission", result["data"]["restoreDocumentToVersion"]["message"]
        )

    def test_restore_version_increments_path_version(self):
        """Test that restoring creates correct version number in path."""
        old_version_id = to_global_id("DocumentType", self.doc_v2.id)
        corpus_id = to_global_id("CorpusType", self.corpus.id)

        mutation = f"""
            mutation {{
                restoreDocumentToVersion(documentId: "{old_version_id}", corpusId: "{corpus_id}") {{
                    ok
                    newVersionNumber
                }}
            }}
        """

        result = self.graphene_client.execute(
            mutation, context_value=type("Request", (), {"user": self.user})()
        )

        self.assertIsNone(result.get("errors"))
        self.assertTrue(
            result["data"]["restoreDocumentToVersion"]["ok"],
            result["data"]["restoreDocumentToVersion"].get("message", ""),
        )
        # Version 4 because we have v1, v2, v3, and now v4 (restored from v2)
        self.assertEqual(
            result["data"]["restoreDocumentToVersion"]["newVersionNumber"], 4
        )

        # Verify path tree is intact
        current_path = DocumentPath.objects.filter(
            document__version_tree_id=self.doc_v1.version_tree_id,
            corpus=self.corpus,
            is_current=True,
        ).first()
        assert current_path is not None
        self.assertEqual(current_path.version_number, 4)
        self.assertIsNotNone(current_path.parent)

    def test_restore_nonexistent_version_fails(self):
        """Test restoring non-existent version fails gracefully."""
        fake_doc_id = to_global_id("DocumentType", 99999)
        corpus_id = to_global_id("CorpusType", self.corpus.id)

        mutation = f"""
            mutation {{
                restoreDocumentToVersion(documentId: "{fake_doc_id}", corpusId: "{corpus_id}") {{
                    ok
                    message
                }}
            }}
        """

        result = self.graphene_client.execute(
            mutation, context_value=type("Request", (), {"user": self.user})()
        )

        self.assertIsNone(result.get("errors"))
        self.assertFalse(result["data"]["restoreDocumentToVersion"]["ok"])
        self.assertIn(
            "not found", result["data"]["restoreDocumentToVersion"]["message"]
        )


class TestVersionAwareSlugResolution(TestCase):
    """Test version-aware document resolution via slugs.

    Tests the versionNumber parameter on documentInCorpusBySlugs query,
    which allows the frontend to resolve a specific historical version
    of a document via the ?v=N URL parameter.
    """

    def setUp(self):
        """Create test data with multiple document versions."""
        self.graphene_client = Client(schema)

        self.user = User.objects.create_user(
            username="slug_version_tester",
            password="testpass123",
            email="slugversion@test.com",
            slug="slug-version-tester",
        )

        self.corpus = Corpus.objects.create(
            title="Slug Version Test Corpus",
            creator=self.user,
            is_public=True,
            slug="slug-version-test-corpus",
        )

        # Grant permissions
        set_permissions_for_obj_to_user(self.user, self.corpus, [PermissionTypes.ALL])

        # Create document v1
        content_v1 = b"Version 1 content"
        self.doc_v1, _, self.path_v1 = import_document(
            corpus=self.corpus,
            path="/versioned_doc.pdf",
            content=content_v1,
            user=self.user,
            title="Versioned Document",
        )
        # Grant permissions for v1
        set_permissions_for_obj_to_user(self.user, self.doc_v1, [PermissionTypes.ALL])

        # Create document v2 at same path
        content_v2 = b"Version 2 content"
        self.doc_v2, _, self.path_v2 = import_document(
            corpus=self.corpus,
            path="/versioned_doc.pdf",
            content=content_v2,
            user=self.user,
            title="Versioned Document",
        )
        # Grant permissions for v2
        set_permissions_for_obj_to_user(self.user, self.doc_v2, [PermissionTypes.ALL])

        # Create v3
        content_v3 = b"Version 3 content"
        self.doc_v3, _, self.path_v3 = import_document(
            corpus=self.corpus,
            path="/versioned_doc.pdf",
            content=content_v3,
            user=self.user,
            title="Versioned Document",
        )
        set_permissions_for_obj_to_user(self.user, self.doc_v3, [PermissionTypes.ALL])

    def _make_request(self):
        return type("Request", (), {"user": self.user})()

    def test_resolve_current_version_without_param(self):
        """When versionNumber is not provided, returns the current (latest) version."""
        # Use any version's slug - the resolver should find the version tree
        # and return the current version
        query = f"""
            query {{
                documentInCorpusBySlugs(
                    userSlug: "{self.user.slug}"
                    corpusSlug: "{self.corpus.slug}"
                    documentSlug: "{self.doc_v3.slug}"
                ) {{
                    id
                    title
                    isLatestVersion
                }}
            }}
        """

        result = self.graphene_client.execute(query, context_value=self._make_request())
        self.assertIsNone(result.get("errors"))
        data = result["data"]["documentInCorpusBySlugs"]
        self.assertIsNotNone(data)
        self.assertEqual(data["id"], to_global_id("DocumentType", self.doc_v3.id))
        self.assertTrue(data["isLatestVersion"])

    def test_resolve_specific_version(self):
        """When versionNumber=1, returns the v1 document."""
        # Use the current slug but request version 1
        query = f"""
            query {{
                documentInCorpusBySlugs(
                    userSlug: "{self.user.slug}"
                    corpusSlug: "{self.corpus.slug}"
                    documentSlug: "{self.doc_v3.slug}"
                    versionNumber: 1
                ) {{
                    id
                    title
                    isLatestVersion
                }}
            }}
        """

        result = self.graphene_client.execute(query, context_value=self._make_request())
        self.assertIsNone(result.get("errors"))
        data = result["data"]["documentInCorpusBySlugs"]
        self.assertIsNotNone(data)
        self.assertEqual(data["id"], to_global_id("DocumentType", self.doc_v1.id))
        self.assertFalse(data["isLatestVersion"])

    def test_resolve_version_2(self):
        """When versionNumber=2, returns the v2 document."""
        query = f"""
            query {{
                documentInCorpusBySlugs(
                    userSlug: "{self.user.slug}"
                    corpusSlug: "{self.corpus.slug}"
                    documentSlug: "{self.doc_v3.slug}"
                    versionNumber: 2
                ) {{
                    id
                    title
                }}
            }}
        """

        result = self.graphene_client.execute(query, context_value=self._make_request())
        self.assertIsNone(result.get("errors"))
        data = result["data"]["documentInCorpusBySlugs"]
        self.assertIsNotNone(data)
        self.assertEqual(data["id"], to_global_id("DocumentType", self.doc_v2.id))

    def test_resolve_nonexistent_version(self):
        """When versionNumber doesn't exist, returns null."""
        query = f"""
            query {{
                documentInCorpusBySlugs(
                    userSlug: "{self.user.slug}"
                    corpusSlug: "{self.corpus.slug}"
                    documentSlug: "{self.doc_v3.slug}"
                    versionNumber: 999
                ) {{
                    id
                }}
            }}
        """

        result = self.graphene_client.execute(query, context_value=self._make_request())
        self.assertIsNone(result.get("errors"))
        self.assertIsNone(result["data"]["documentInCorpusBySlugs"])

    def test_resolve_deleted_version_returns_null(self):
        """When the requested version's path is deleted, returns null."""
        # Delete doc v2's path so it is marked is_deleted=True
        delete_document(
            corpus=self.corpus,
            path="/versioned_doc.pdf",
            user=self.user,
        )
        # After delete, v3's current path is marked deleted.
        # Re-import so there's a new current, and now v3's old path is deleted.
        import_document(
            corpus=self.corpus,
            path="/versioned_doc.pdf",
            content=b"Version 4 content",
            user=self.user,
            title="Versioned Document",
        )
        # Manually mark v1's path as deleted to test the filter
        DocumentPath.objects.filter(
            document=self.doc_v1,
            corpus=self.corpus,
        ).update(is_deleted=True)

        query = f"""
            query {{
                documentInCorpusBySlugs(
                    userSlug: "{self.user.slug}"
                    corpusSlug: "{self.corpus.slug}"
                    documentSlug: "{self.doc_v3.slug}"
                    versionNumber: 1
                ) {{
                    id
                }}
            }}
        """

        result = self.graphene_client.execute(query, context_value=self._make_request())
        self.assertIsNone(result.get("errors"))
        # Version 1's path is deleted, so it should not be resolvable
        self.assertIsNone(result["data"]["documentInCorpusBySlugs"])

    def test_resolve_version_using_old_slug(self):
        """Resolution works even when using an older version's slug."""
        # v1 has its own slug since each Document is a separate record.
        # The resolver should still find the version tree via the slug.
        query = f"""
            query {{
                documentInCorpusBySlugs(
                    userSlug: "{self.user.slug}"
                    corpusSlug: "{self.corpus.slug}"
                    documentSlug: "{self.doc_v1.slug}"
                    versionNumber: 3
                ) {{
                    id
                    title
                }}
            }}
        """

        result = self.graphene_client.execute(query, context_value=self._make_request())
        self.assertIsNone(result.get("errors"))
        data = result["data"]["documentInCorpusBySlugs"]
        self.assertIsNotNone(data)
        self.assertEqual(data["id"], to_global_id("DocumentType", self.doc_v3.id))


class TestCorpusVersionsField(TestCase):
    """Test the corpusVersions field on DocumentType.

    The corpusVersions field returns all versions of a document in a specific
    corpus, used by the version selector UI dropdown.
    """

    def setUp(self):
        self.graphene_client = Client(schema)

        self.user = User.objects.create_user(
            username="corpus_versions_tester",
            password="testpass123",
            email="corpusversions@test.com",
        )

        self.corpus = Corpus.objects.create(
            title="Corpus Versions Test Corpus",
            creator=self.user,
            is_public=True,
        )

        # Create 3 versions
        self.doc_v1, _, _ = import_document(
            corpus=self.corpus,
            path="/multi_version.pdf",
            content=b"V1",
            user=self.user,
            title="Multi Version Doc",
        )
        set_permissions_for_obj_to_user(self.user, self.doc_v1, [PermissionTypes.ALL])

        self.doc_v2, _, _ = import_document(
            corpus=self.corpus,
            path="/multi_version.pdf",
            content=b"V2",
            user=self.user,
            title="Multi Version Doc",
        )
        set_permissions_for_obj_to_user(self.user, self.doc_v2, [PermissionTypes.ALL])

        self.doc_v3, _, _ = import_document(
            corpus=self.corpus,
            path="/multi_version.pdf",
            content=b"V3",
            user=self.user,
            title="Multi Version Doc",
        )
        set_permissions_for_obj_to_user(self.user, self.doc_v3, [PermissionTypes.ALL])

    def _make_request(self):
        return type("Request", (), {"user": self.user})()

    def test_corpus_versions_returns_all_versions(self):
        """corpusVersions should return all 3 versions."""
        corpus_id = to_global_id("CorpusType", self.corpus.id)
        doc_id = to_global_id("DocumentType", self.doc_v3.id)

        query = f"""
            query {{
                document(id: "{doc_id}") {{
                    id
                    corpusVersions(corpusId: "{corpus_id}") {{
                        versionNumber
                        documentId
                        documentSlug
                        created
                        isCurrent
                    }}
                }}
            }}
        """

        result = self.graphene_client.execute(query, context_value=self._make_request())
        self.assertIsNone(result.get("errors"))

        versions = result["data"]["document"]["corpusVersions"]
        self.assertEqual(len(versions), 3)

        # Versions should be sorted by version_number ascending
        self.assertEqual(versions[0]["versionNumber"], 1)
        self.assertEqual(versions[1]["versionNumber"], 2)
        self.assertEqual(versions[2]["versionNumber"], 3)

        # Only the latest should be current
        self.assertFalse(versions[0]["isCurrent"])
        self.assertFalse(versions[1]["isCurrent"])
        self.assertTrue(versions[2]["isCurrent"])

    def test_corpus_versions_document_ids_are_correct(self):
        """Each version entry should map to the correct Document."""
        corpus_id = to_global_id("CorpusType", self.corpus.id)
        doc_id = to_global_id("DocumentType", self.doc_v3.id)

        query = f"""
            query {{
                document(id: "{doc_id}") {{
                    corpusVersions(corpusId: "{corpus_id}") {{
                        versionNumber
                        documentId
                    }}
                }}
            }}
        """

        result = self.graphene_client.execute(query, context_value=self._make_request())
        self.assertIsNone(result.get("errors"))

        versions = result["data"]["document"]["corpusVersions"]
        v1_id = to_global_id("DocumentType", self.doc_v1.id)
        v2_id = to_global_id("DocumentType", self.doc_v2.id)
        v3_id = to_global_id("DocumentType", self.doc_v3.id)

        self.assertEqual(versions[0]["documentId"], v1_id)
        self.assertEqual(versions[1]["documentId"], v2_id)
        self.assertEqual(versions[2]["documentId"], v3_id)

    def test_corpus_versions_in_public_corpus_visible_to_all(self):
        """In a public corpus, all versions are visible because documents
        in public corpuses inherit is_public=True."""
        # Create a second user with only corpus READ and doc v3 READ
        other_user = User.objects.create_user(
            username="limited_viewer",
            password="testpass123",
            email="limited@test.com",
        )
        # Grant corpus READ so they can query
        set_permissions_for_obj_to_user(other_user, self.corpus, [PermissionTypes.READ])
        # Grant READ only on v3 (but all versions are public via corpus)
        set_permissions_for_obj_to_user(other_user, self.doc_v3, [PermissionTypes.READ])

        corpus_id = to_global_id("CorpusType", self.corpus.id)
        doc_id = to_global_id("DocumentType", self.doc_v3.id)

        query = f"""
            query {{
                document(id: "{doc_id}") {{
                    corpusVersions(corpusId: "{corpus_id}") {{
                        versionNumber
                        documentId
                    }}
                }}
            }}
        """

        request = type("Request", (), {"user": other_user})()
        result = self.graphene_client.execute(query, context_value=request)
        self.assertIsNone(result.get("errors"))

        versions = result["data"]["document"]["corpusVersions"]
        # All versions are in a public corpus so they inherit is_public=True.
        # The limited_viewer should see all 3 versions.
        self.assertEqual(len(versions), 3)
        version_numbers = [v["versionNumber"] for v in versions]
        self.assertIn(1, version_numbers)
        self.assertIn(2, version_numbers)
        self.assertIn(3, version_numbers)

    def test_corpus_versions_excludes_deleted_paths(self):
        """corpusVersions should not include versions with deleted paths."""
        # Delete the document (marks current path as deleted)
        delete_document(
            corpus=self.corpus,
            path="/multi_version.pdf",
            user=self.user,
        )
        # Manually mark v1's path as deleted too
        DocumentPath.objects.filter(
            document=self.doc_v1,
            corpus=self.corpus,
        ).update(is_deleted=True)

        corpus_id = to_global_id("CorpusType", self.corpus.id)
        doc_id = to_global_id("DocumentType", self.doc_v3.id)

        query = f"""
            query {{
                document(id: "{doc_id}") {{
                    corpusVersions(corpusId: "{corpus_id}") {{
                        versionNumber
                    }}
                }}
            }}
        """

        result = self.graphene_client.execute(query, context_value=self._make_request())
        self.assertIsNone(result.get("errors"))

        versions = result["data"]["document"]["corpusVersions"]
        version_numbers = [v["versionNumber"] for v in versions]
        # v1 and v3 paths are deleted, only v2 should remain
        self.assertNotIn(1, version_numbers)
        self.assertIn(2, version_numbers)
        self.assertNotIn(3, version_numbers)

    def test_single_version_document(self):
        """A document with no version history should return a single entry."""
        single_doc, _, _ = import_document(
            corpus=self.corpus,
            path="/single.pdf",
            content=b"Single",
            user=self.user,
            title="Single Doc",
        )
        set_permissions_for_obj_to_user(self.user, single_doc, [PermissionTypes.ALL])

        corpus_id = to_global_id("CorpusType", self.corpus.id)
        doc_id = to_global_id("DocumentType", single_doc.id)

        query = f"""
            query {{
                document(id: "{doc_id}") {{
                    corpusVersions(corpusId: "{corpus_id}") {{
                        versionNumber
                        isCurrent
                    }}
                }}
            }}
        """

        result = self.graphene_client.execute(query, context_value=self._make_request())
        self.assertIsNone(result.get("errors"))

        versions = result["data"]["document"]["corpusVersions"]
        self.assertEqual(len(versions), 1)
        self.assertEqual(versions[0]["versionNumber"], 1)
        self.assertTrue(versions[0]["isCurrent"])

    def test_version_number_cannot_cross_version_trees(self):
        """corpusVersions must not leak versions from a different version tree."""
        # Create a separate document at a different path (different version tree)
        other_doc, _, _ = import_document(
            corpus=self.corpus,
            path="/other.pdf",
            content=b"Other",
            user=self.user,
            title="Other Doc",
        )
        set_permissions_for_obj_to_user(self.user, other_doc, [PermissionTypes.ALL])

        corpus_id = to_global_id("CorpusType", self.corpus.id)
        other_doc_id = to_global_id("DocumentType", other_doc.id)

        query = f"""
            query {{
                document(id: "{other_doc_id}") {{
                    corpusVersions(corpusId: "{corpus_id}") {{
                        versionNumber
                        documentId
                    }}
                }}
            }}
        """

        result = self.graphene_client.execute(query, context_value=self._make_request())
        self.assertIsNone(result.get("errors"))

        versions = result["data"]["document"]["corpusVersions"]
        # other_doc has its own version tree — it must only see its own v1,
        # not the 3 versions from the multi_version.pdf tree.
        self.assertEqual(len(versions), 1)
        self.assertEqual(versions[0]["versionNumber"], 1)
        version_doc_id = versions[0]["documentId"]
        self.assertEqual(version_doc_id, to_global_id("DocumentType", other_doc.id))

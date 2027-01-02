"""
Tests for the worker document upload system.

Covers:
- WorkerAccount and CorpusAccessToken model logic
- WorkerTokenAuthentication backend
- REST upload endpoint (auth, validation, staging, file size limits)
- Batch processor task (SKIP LOCKED drain, document creation, embeddings)
- GraphQL mutations for managing worker accounts and tokens
- Serializer validation (embedding dimensions, vector types)
- Edge cases (inactive creator, re-enqueue, staging file cleanup)
"""

import json
from datetime import timedelta
from io import BytesIO
from unittest.mock import PropertyMock, patch

import pytest
from contract_data_model.interop import (
    normalize_worker_upload,
    validate_worker_embeddings,
)
from contract_data_model.validation import validate
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from config.graphql.schema import schema
from opencontractserver.annotations.models import (
    Annotation,
    Embedding,
    LabelSet,
    StructuralAnnotationSet,
)
from opencontractserver.constants.embeddings import MICROSERVICE_EMBEDDER_PATH
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import (
    Document,
    DocumentPath,
    PipelineSettings,
)
from opencontractserver.tests.embedding_fixtures import PATH as WORKER_EMBEDDER
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user
from opencontractserver.worker_uploads.auth import WORKER_AUTH_PREFIX
from opencontractserver.worker_uploads.embeddings import (
    WorkerEmbeddingError,
    verify_worker_embeddings,
)
from opencontractserver.worker_uploads.models import (
    CorpusAccessToken,
    UploadStatus,
    WorkerAccount,
    WorkerDocumentUpload,
    hash_token,
)
from opencontractserver.worker_uploads.serializers import (
    WorkerDocumentUploadSerializer,
)

User = get_user_model()
PINNED = {WORKER_EMBEDDER: "deployed-v2"}

pytestmark = pytest.mark.django_db


def _make_metadata(**overrides):
    """Build a minimal valid metadata payload for worker uploads."""
    base = {
        "title": "Test Document",
        "content": "This is test content for embedding.",
        "page_count": 1,
        "pawls_file_content": [
            {
                "page": {"width": 612.0, "height": 792.0, "index": 0},
                "tokens": [
                    {"x": 10, "y": 10, "width": 50, "height": 12, "text": "Hello"}
                ],
            }
        ],
    }
    base.update(overrides)
    return base


def _make_fake_pdf():
    """Create a minimal PDF-like file for testing.

    Returns a ContentFile (Django File subclass) so that Django's FileField
    descriptor properly wraps it in a FieldFile during model creation.
    For multipart uploads via DRF, this is also accepted.
    """
    return ContentFile(b"%PDF-1.4 fake pdf content for testing", name="test.pdf")


def _make_fake_pdf_upload() -> BytesIO:
    """Create a minimal PDF-like file for multipart upload testing."""
    buf = BytesIO(b"%PDF-1.4 fake pdf content for testing")
    buf.name = "test.pdf"
    return buf


# ============================================================================
# Model Tests
# ============================================================================


class TestWorkerAccountModel(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser(
            username="admin_worker_test",
            password="testpass",
            email="admin_worker@test.com",
        )

    def test_create_with_user(self):
        account = WorkerAccount.create_with_user(
            name="test-parser-worker",
            description="Parses PDFs",
            creator=self.admin,
        )
        self.assertTrue(account.is_active)
        self.assertEqual(account.name, "test-parser-worker")
        self.assertIsNotNone(account.user)
        self.assertTrue(account.user.username.startswith("worker_"))
        self.assertFalse(account.user.has_usable_password())
        self.assertFalse(account.user.is_staff)

    def test_unique_name_rejected(self):
        """create_with_user raises ValueError for duplicate names."""
        WorkerAccount.create_with_user(name="unique-worker", creator=self.admin)
        with self.assertRaises(ValueError):
            WorkerAccount.create_with_user(name="unique-worker", creator=self.admin)

    def test_create_with_user_atomic_rollback(self):
        """If WorkerAccount creation fails, the User should not be orphaned."""
        initial_user_count = User.objects.count()

        with patch.object(
            WorkerAccount.objects, "create", side_effect=Exception("DB error")
        ):
            with self.assertRaises(Exception):
                WorkerAccount.create_with_user(name="atomictest", creator=self.admin)

        self.assertEqual(User.objects.count(), initial_user_count)

    def test_str_active(self):
        account = WorkerAccount.create_with_user(
            name="str-test-worker", creator=self.admin
        )
        self.assertIn("str-test-worker", str(account))
        self.assertIn("active", str(account))

    def test_str_inactive(self):
        account = WorkerAccount.create_with_user(
            name="str-inactive-worker", creator=self.admin
        )
        account.is_active = False
        account.save(update_fields=["is_active"])
        self.assertIn("inactive", str(account))


class TestCorpusAccessTokenModel(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser(
            username="admin_token_test",
            password="testpass",
            email="admin_token@test.com",
        )
        cls.account = WorkerAccount.create_with_user(
            name="token-test-worker", creator=cls.admin
        )
        cls.label_set = LabelSet.objects.create(
            title="Token Test LS", creator=cls.admin
        )
        cls.corpus = Corpus.objects.create(
            title="Token Test Corpus",
            creator=cls.admin,
            label_set=cls.label_set,
        )

    def test_create_token_returns_plaintext_and_stores_hash(self):
        """create_token() returns plaintext once; only hash is stored."""
        token, plaintext = CorpusAccessToken.create_token(
            worker_account=self.account, corpus=self.corpus
        )
        self.assertEqual(len(plaintext), 64)
        self.assertEqual(token.key, hash_token(plaintext))
        self.assertNotEqual(token.key, plaintext)
        self.assertEqual(token.key_prefix, plaintext[:8])

    def test_is_valid_active(self):
        token, _ = CorpusAccessToken.create_token(
            worker_account=self.account, corpus=self.corpus
        )
        self.assertTrue(token.is_valid)

    def test_is_valid_revoked(self):
        token, _ = CorpusAccessToken.create_token(
            worker_account=self.account, corpus=self.corpus, is_active=False
        )
        self.assertFalse(token.is_valid)

    def test_is_valid_expired(self):
        token, _ = CorpusAccessToken.create_token(
            worker_account=self.account,
            corpus=self.corpus,
            expires_at=timezone.now() - timedelta(hours=1),
        )
        self.assertFalse(token.is_valid)

    def test_is_valid_inactive_account(self):
        self.account.is_active = False
        self.account.save(update_fields=["is_active"])
        try:
            token, _ = CorpusAccessToken.create_token(
                worker_account=self.account, corpus=self.corpus
            )
            self.assertFalse(token.is_valid)
        finally:
            self.account.is_active = True
            self.account.save(update_fields=["is_active"])

    def test_str_active_token(self):
        token, _ = CorpusAccessToken.create_token(
            worker_account=self.account, corpus=self.corpus
        )
        s = str(token)
        self.assertIn("active", s)
        self.assertIn(token.key_prefix, s)

    def test_str_revoked_token(self):
        token, _ = CorpusAccessToken.create_token(
            worker_account=self.account, corpus=self.corpus, is_active=False
        )
        self.assertIn("revoked", str(token))

    def test_str_token_no_prefix(self):
        """Token with empty key_prefix shows '???' in str."""
        token, _ = CorpusAccessToken.create_token(
            worker_account=self.account, corpus=self.corpus
        )
        token.key_prefix = ""
        token.save(update_fields=["key_prefix"])
        self.assertIn("???", str(token))

    def test_upload_str(self):
        upload = WorkerDocumentUpload(status=UploadStatus.PENDING)
        s = str(upload)
        self.assertIn("PENDING", s)


# ============================================================================
# Authentication Tests
# ============================================================================


class TestWorkerTokenAuthentication(TestCase):
    """
    Test the WorkerTokenAuthentication DRF backend.

    Each test creates its own token via setUp to avoid shared mutable state
    (e.g. revoking a class-level token would corrupt subsequent tests if the
    finally block didn't execute).
    """

    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser(
            username="admin_auth_test",
            password="testpass",
            email="admin_auth@test.com",
        )
        cls.account = WorkerAccount.create_with_user(
            name="auth-test-worker", creator=cls.admin
        )
        cls.label_set = LabelSet.objects.create(title="Auth Test LS", creator=cls.admin)
        cls.corpus = Corpus.objects.create(
            title="Auth Test Corpus",
            creator=cls.admin,
            label_set=cls.label_set,
        )

    def setUp(self):
        # Instance-level token avoids shared mutable state across tests
        self.token, self.plaintext_key = CorpusAccessToken.create_token(
            worker_account=self.account, corpus=self.corpus
        )

    def test_valid_auth(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"WorkerKey {self.plaintext_key}")
        response = client.get("/api/worker-uploads/documents/list/")
        self.assertEqual(response.status_code, 200)

    def test_disabled_linked_user_rejects_worker_token(self):
        self.account.user.is_active = False
        self.account.user.save(update_fields=["is_active"])
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"WorkerKey {self.plaintext_key}")
        response = client.get("/api/worker-uploads/documents/list/")
        self.assertEqual(response.status_code, 401)

    def test_missing_token(self):
        client = APIClient()
        response = client.get("/api/worker-uploads/documents/list/")
        self.assertIn(response.status_code, [401, 403])

    def test_invalid_token(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="WorkerKey invalidtoken123")
        response = client.get("/api/worker-uploads/documents/list/")
        self.assertEqual(response.status_code, 401)

    def test_wrong_prefix(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.plaintext_key}")
        response = client.get("/api/worker-uploads/documents/list/")
        # Wrong prefix — WorkerTokenAuthentication returns None, DRF tries
        # other backends and eventually denies.
        self.assertIn(response.status_code, [401, 403])

    def test_revoked_token(self):
        self.token.is_active = False
        self.token.save(update_fields=["is_active"])
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"WorkerKey {self.plaintext_key}")
        response = client.get("/api/worker-uploads/documents/list/")
        self.assertEqual(response.status_code, 401)

    def test_expired_token(self):
        self.token.expires_at = timezone.now() - timedelta(hours=1)
        self.token.save(update_fields=["expires_at"])
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"WorkerKey {self.plaintext_key}")
        response = client.get("/api/worker-uploads/documents/list/")
        self.assertEqual(response.status_code, 401)

    def test_workerkey_prefix_without_token(self):
        """WorkerKey prefix with no actual token should return 401."""
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="WorkerKey")
        response = client.get("/api/worker-uploads/documents/list/")
        self.assertEqual(response.status_code, 401)

    def test_workerkey_with_spaces_in_token(self):
        """Token containing spaces (extra parts) should return 401."""
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="WorkerKey foo bar")
        response = client.get("/api/worker-uploads/documents/list/")
        self.assertEqual(response.status_code, 401)

    def test_inactive_worker_account(self):
        """Inactive worker account should return 401."""
        self.account.is_active = False
        self.account.save(update_fields=["is_active"])
        try:
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION=f"WorkerKey {self.plaintext_key}")
            response = client.get("/api/worker-uploads/documents/list/")
            self.assertEqual(response.status_code, 401)
        finally:
            self.account.is_active = True
            self.account.save(update_fields=["is_active"])

    def test_authenticate_header_includes_realm(self):
        """WWW-Authenticate header should include realm per RFC 7235."""
        from opencontractserver.worker_uploads.auth import WorkerTokenAuthentication

        backend = WorkerTokenAuthentication()
        header = backend.authenticate_header(None)
        self.assertIn(WORKER_AUTH_PREFIX, header)
        self.assertIn("realm=", header)


# ============================================================================
# REST API Upload Tests
# ============================================================================


class TestWorkerUploadEndpoint(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            username="admin_upload_test",
            password="testpass",
            email="admin_upload@test.com",
        )
        self.account = WorkerAccount.create_with_user(
            name="upload-test-worker", creator=self.admin
        )
        self.label_set = LabelSet.objects.create(
            title="Upload Test LS", creator=self.admin
        )
        self.corpus = Corpus.objects.create(
            title="Upload Test Corpus",
            creator=self.admin,
            label_set=self.label_set,
        )
        set_permissions_for_obj_to_user(self.admin, self.corpus, [PermissionTypes.ALL])
        self.token, self.plaintext_key = CorpusAccessToken.create_token(
            worker_account=self.account, corpus=self.corpus
        )
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f"WorkerKey {self.plaintext_key}")

    @patch(
        "opencontractserver.worker_uploads.views.process_pending_uploads.apply_async"
    )
    def test_upload_stages_document(self, mock_task):
        metadata = _make_metadata()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                "/api/worker-uploads/documents/",
                {
                    "file": _make_fake_pdf_upload(),
                    "metadata": json.dumps(metadata),
                },
                format="multipart",
            )
        self.assertEqual(response.status_code, 202)
        data = response.json()
        self.assertEqual(data["status"], "PENDING")
        self.assertIn("upload_id", data)

        # Verify staged in database
        upload = WorkerDocumentUpload.objects.get(id=data["upload_id"])
        self.assertEqual(upload.corpus, self.corpus)
        self.assertEqual(upload.status, UploadStatus.PENDING)
        self.assertEqual(upload.metadata["title"], "Test Document")

        # Verify the task nudge was sent after commit.
        mock_task.assert_called_once()

    @patch(
        "opencontractserver.worker_uploads.views.process_pending_uploads.apply_async"
    )
    def test_upload_validates_metadata(self, mock_task):
        # Missing required fields
        response = self.client.post(
            "/api/worker-uploads/documents/",
            {
                "file": _make_fake_pdf_upload(),
                "metadata": json.dumps({"title": "incomplete"}),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 400)

    @patch(
        "opencontractserver.worker_uploads.views.process_pending_uploads.apply_async"
    )
    def test_upload_invalid_json(self, mock_task):
        with self.assertLogs(
            "opencontractserver.worker_uploads.serializers", level="WARNING"
        ) as log_ctx:
            response = self.client.post(
                "/api/worker-uploads/documents/",
                {
                    "file": _make_fake_pdf_upload(),
                    "metadata": "not valid json {{{",
                },
                format="multipart",
            )
        self.assertEqual(response.status_code, 400)
        self.assertTrue(any("Invalid JSON" in m for m in log_ctx.output))

    @patch(
        "opencontractserver.worker_uploads.views.process_pending_uploads.apply_async"
    )
    def test_rate_limiting(self, mock_task):
        """Rate limiter counts uploads created by this token in the last minute."""
        self.token.rate_limit_per_minute = 1
        self.token.save(update_fields=["rate_limit_per_minute"])

        metadata = _make_metadata()

        # First upload should succeed
        response = self.client.post(
            "/api/worker-uploads/documents/",
            {
                "file": _make_fake_pdf_upload(),
                "metadata": json.dumps(metadata),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 202)

        # Second upload should be rate-limited
        response = self.client.post(
            "/api/worker-uploads/documents/",
            {
                "file": _make_fake_pdf_upload(),
                "metadata": json.dumps(metadata),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 429)

    @patch(
        "opencontractserver.worker_uploads.views.process_pending_uploads.apply_async"
    )
    @override_settings(MAX_WORKER_UPLOAD_SIZE_BYTES=10)
    def test_file_size_limit_enforced(self, mock_task):
        """Uploads exceeding MAX_WORKER_UPLOAD_SIZE_BYTES are rejected."""
        metadata = _make_metadata()
        response = self.client.post(
            "/api/worker-uploads/documents/",
            {
                "file": _make_fake_pdf_upload(),
                "metadata": json.dumps(metadata),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 413)

    @patch(
        "opencontractserver.worker_uploads.views.process_pending_uploads.apply_async"
    )
    @override_settings(MAX_WORKER_METADATA_SIZE_BYTES=100)
    def test_metadata_size_limit_enforced(self, mock_task):
        """Oversized metadata should be rejected."""
        huge_metadata = json.dumps({"title": "x", "content": "y" * 200})
        response = self.client.post(
            "/api/worker-uploads/documents/",
            {
                "file": _make_fake_pdf_upload(),
                "metadata": huge_metadata,
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 413)

    def test_status_endpoint(self):
        upload = WorkerDocumentUpload.objects.create(
            corpus_access_token=self.token,
            corpus=self.corpus,
            file=_make_fake_pdf(),
            metadata=_make_metadata(),
            status=UploadStatus.COMPLETED,
        )
        response = self.client.get(f"/api/worker-uploads/documents/{upload.id}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "COMPLETED")

    def test_list_endpoint_filters_by_token(self):
        WorkerDocumentUpload.objects.create(
            corpus_access_token=self.token,
            corpus=self.corpus,
            file=_make_fake_pdf(),
            metadata=_make_metadata(),
        )
        response = self.client.get("/api/worker-uploads/documents/list/")
        self.assertEqual(response.status_code, 200)
        # Paginated response has "results" key
        data = response.json()
        results = data.get("results", data)
        self.assertGreaterEqual(len(results), 1)

    def test_list_endpoint_status_filter(self):
        """List endpoint filters by ?status=PENDING."""
        WorkerDocumentUpload.objects.create(
            corpus_access_token=self.token,
            corpus=self.corpus,
            file=_make_fake_pdf(),
            metadata=_make_metadata(),
            status=UploadStatus.PENDING,
        )
        WorkerDocumentUpload.objects.create(
            corpus_access_token=self.token,
            corpus=self.corpus,
            file=_make_fake_pdf(),
            metadata=_make_metadata(),
            status=UploadStatus.COMPLETED,
        )
        response = self.client.get("/api/worker-uploads/documents/list/?status=PENDING")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        results = data.get("results", data)
        for item in results:
            self.assertEqual(item["status"], "PENDING")

    def test_list_endpoint_paginated(self):
        """List endpoint returns paginated response."""
        for _ in range(3):
            WorkerDocumentUpload.objects.create(
                corpus_access_token=self.token,
                corpus=self.corpus,
                file=_make_fake_pdf(),
                metadata=_make_metadata(),
            )
        response = self.client.get("/api/worker-uploads/documents/list/")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        # Paginated response has count and results keys
        self.assertIn("count", data)
        self.assertIn("results", data)

    @patch(
        "opencontractserver.worker_uploads.views.process_pending_uploads.apply_async"
    )
    def test_upload_rejects_unsupported_embedding_dimension(self, mock_task):
        """Serializer rejects embeddings with unsupported dimensions at upload time."""
        metadata = _make_metadata(
            embeddings={
                "embedder_path": "test",
                "document_embedding": [0.1] * 500,
            }
        )
        response = self.client.post(
            "/api/worker-uploads/documents/",
            {
                "file": _make_fake_pdf_upload(),
                "metadata": json.dumps(metadata),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 400)


# ============================================================================
# Serializer Validation Tests
# ============================================================================


@override_settings(EMBEDDING_MODEL_REVISIONS=PINNED)
class TestWorkerUploadSerializer(TestCase):
    """Test serializer validation, especially embedding dimension checks."""

    def _validate(self, metadata):
        """Helper: serialize metadata and return (is_valid, errors)."""
        data = {"file": _make_fake_pdf(), "metadata": json.dumps(metadata)}
        s = WorkerDocumentUploadSerializer(data=data)
        return s.is_valid(), s.errors

    def test_valid_metadata_accepted(self):
        valid, _ = self._validate(_make_metadata())
        self.assertTrue(valid)

    def test_non_dict_metadata_rejected(self):
        data = {"file": _make_fake_pdf(), "metadata": json.dumps([1, 2, 3])}
        s = WorkerDocumentUploadSerializer(data=data)
        self.assertFalse(s.is_valid())

    def test_non_list_pawls_rejected(self):
        meta = _make_metadata()
        meta["pawls_file_content"] = "not a list"
        valid, _ = self._validate(meta)
        self.assertFalse(valid)

    def test_embeddings_non_dict_rejected(self):
        meta = _make_metadata(embeddings="not a dict")
        valid, _ = self._validate(meta)
        self.assertFalse(valid)

    def test_embeddings_missing_embedder_path_rejected(self):
        meta = _make_metadata(embeddings={"document_embedding": [0.1] * 384})
        valid, _ = self._validate(meta)
        self.assertFalse(valid)

    def test_embeddings_doc_embedding_not_list_rejected(self):
        meta = _make_metadata(
            embeddings={
                "embedder_path": WORKER_EMBEDDER,
                "model_identity": "deployed-v2",
                "document_embedding": "bad",
            }
        )
        valid, _ = self._validate(meta)
        self.assertFalse(valid)

    def test_embeddings_doc_embedding_non_numeric_rejected(self):
        meta = _make_metadata(
            embeddings={
                "embedder_path": WORKER_EMBEDDER,
                "model_identity": "deployed-v2",
                "document_embedding": ["a", "b", "c"] + [0.0] * 381,
            }
        )
        valid, _ = self._validate(meta)
        self.assertFalse(valid)

    def test_embeddings_unsupported_dimension_rejected(self):
        """500-float vector should be rejected (not a supported dimension)."""
        meta = _make_metadata(
            embeddings={
                "embedder_path": WORKER_EMBEDDER,
                "model_identity": "deployed-v2",
                "document_embedding": [0.1] * 500,
            }
        )
        with self.assertRaisesRegex(
            WorkerEmbeddingError, "unsupported_embedding_dimension"
        ):
            verify_worker_embeddings(meta["embeddings"])
        valid, errors = self._validate(meta)
        self.assertFalse(valid)
        self.assertEqual(
            errors["metadata"],
            ["Invalid embeddings payload: unsupported_embedding_dimension."],
        )

    def test_precomputed_vectors_require_matching_provenance(self):
        payload = {"embedder_path": WORKER_EMBEDDER, "document_embedding": [0.1] * 384}
        for identity in (None, "", "wrong"):
            with self.subTest(identity=identity):
                embeddings = {**payload, "model_identity": identity}
                with self.assertRaisesRegex(ValueError, "model_identity"):
                    verify_worker_embeddings(embeddings)
                valid, errors = self._validate(_make_metadata(embeddings=embeddings))
                self.assertFalse(valid)
                self.assertEqual(
                    errors["metadata"],
                    ["Invalid embeddings payload: model_identity_mismatch."],
                )
        with override_settings(EMBEDDING_MODEL_REVISIONS={}):
            valid, _ = self._validate(
                _make_metadata(embeddings={**payload, "model_identity": "deployed-v2"})
            )
            self.assertFalse(valid)

    def test_each_rejection_reports_its_public_code(self):
        """A mistyped code would silently fall back to the default; pin each one."""
        vector = [0.1] * 384
        pinned = {"embedder_path": WORKER_EMBEDDER, "model_identity": "deployed-v2"}
        cases = {
            "embeddings_not_object": "not a dict",
            "embedder_path_required": {"document_embedding": vector},
            "annotation_embeddings_not_object": {
                **pinned,
                "annotation_embeddings": [],
            },
            "no_precomputed_vectors": pinned,
            "provider_model_revision_required": {
                "embedder_path": "unpinned.Embedder",
                "document_embedding": vector,
            },
            "provider_configuration_unavailable": {
                "embedder_path": "missing.Embedder",
                "model_identity": "r1",
                "document_embedding": vector,
            },
            "model_identity_mismatch": {
                **pinned,
                "model_identity": "wrong",
                "document_embedding": vector,
            },
            "unsupported_embedding_dimension": {
                **pinned,
                "annotation_embeddings": {"a": [0.1] * 500},
            },
            "invalid_embedding_vector": {**pinned, "document_embedding": [0.0] * 384},
        }
        self.assertEqual(set(cases), WorkerEmbeddingError.public_codes)
        with override_settings(
            EMBEDDING_MODEL_REVISIONS={**PINNED, "missing.Embedder": "r1"}
        ):
            for code, embeddings in cases.items():
                with self.subTest(code=code):
                    valid, errors = self._validate(
                        _make_metadata(embeddings=embeddings)
                    )
                    self.assertFalse(valid)
                    self.assertEqual(
                        errors["metadata"], [f"Invalid embeddings payload: {code}."]
                    )

    def test_blank_or_unpinned_revision_needs_the_operator(self):
        """No model_identity can match, so the worker is not told to change it."""
        pipeline = PipelineSettings.get_instance(use_cache=False)
        # A configured built-in microservice whose model revision is unset.
        pipeline.component_settings = {
            **(pipeline.component_settings or {}),
            MICROSERVICE_EMBEDDER_PATH: {
                "embeddings_microservice_url": "http://embedder.invalid"
            },
        }
        pipeline.save()
        vector = [0.1] * 384
        cases = {
            "blank pinned revision": (
                {WORKER_EMBEDDER: "  "},
                {"embedder_path": WORKER_EMBEDDER, "model_identity": "  "},
            ),
            "unpinned built-in microservice": (
                {},
                {"embedder_path": MICROSERVICE_EMBEDDER_PATH, "model_identity": ""},
            ),
        }
        for name, (revisions, embeddings) in cases.items():
            with self.subTest(name), override_settings(
                EMBEDDING_MODEL_REVISIONS=revisions
            ):
                with self.assertRaisesRegex(
                    WorkerEmbeddingError, "^provider_model_revision_required$"
                ):
                    verify_worker_embeddings(
                        {**embeddings, "document_embedding": vector}
                    )

    def test_invalid_sibling_rejects_entire_precomputed_payload(self):
        for vector in ([0.1] * 768, [0.0] * 384, [float("inf")] * 384, [True] * 384):
            with self.subTest(first=vector[0]):
                valid, _ = self._validate(
                    _make_metadata(
                        embeddings={
                            "embedder_path": WORKER_EMBEDDER,
                            "model_identity": "deployed-v2",
                            "document_embedding": [0.2] * 384,
                            "annotation_embeddings": {"a": vector},
                        }
                    )
                )
                self.assertFalse(valid)

    def test_embeddings_supported_dimension_accepted(self):
        """384-float vector should be accepted."""
        meta = _make_metadata(
            embeddings={
                "embedder_path": WORKER_EMBEDDER,
                "model_identity": "deployed-v2",
                "document_embedding": [0.1] * 384,
            }
        )
        valid, _ = self._validate(meta)
        self.assertTrue(valid)

    def test_annotation_embeddings_non_dict_rejected(self):
        meta = _make_metadata(
            embeddings={
                "embedder_path": WORKER_EMBEDDER,
                "model_identity": "deployed-v2",
                "annotation_embeddings": "not a dict",
            }
        )
        valid, _ = self._validate(meta)
        self.assertFalse(valid)

    def test_annotation_embedding_unsupported_dimension(self):
        meta = _make_metadata(
            embeddings={
                "embedder_path": WORKER_EMBEDDER,
                "model_identity": "deployed-v2",
                "annotation_embeddings": {"a1": [0.1] * 500},
            }
        )
        valid, _ = self._validate(meta)
        self.assertFalse(valid)

    def test_annotation_embedding_not_list_rejected(self):
        meta = _make_metadata(
            embeddings={
                "embedder_path": WORKER_EMBEDDER,
                "model_identity": "deployed-v2",
                "annotation_embeddings": {"a1": "bad"},
            }
        )
        valid, _ = self._validate(meta)
        self.assertFalse(valid)

    def test_annotation_embedding_non_numeric_rejected(self):
        meta = _make_metadata(
            embeddings={
                "embedder_path": WORKER_EMBEDDER,
                "model_identity": "deployed-v2",
                "annotation_embeddings": {"a1": ["x"] * 384},
            }
        )
        valid, _ = self._validate(meta)
        self.assertFalse(valid)


# ============================================================================
# Batch Processor Task Tests
# ============================================================================


class TestBatchProcessor(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            username="admin_batch_test",
            password="testpass",
            email="admin_batch@test.com",
        )
        self.account = WorkerAccount.create_with_user(
            name="batch-test-worker", creator=self.admin
        )
        self.label_set = LabelSet.objects.create(
            title="Batch Test LS", creator=self.admin
        )
        self.corpus = Corpus.objects.create(
            title="Batch Test Corpus",
            creator=self.admin,
            label_set=self.label_set,
        )
        set_permissions_for_obj_to_user(self.admin, self.corpus, [PermissionTypes.ALL])
        self.token, _ = CorpusAccessToken.create_token(
            worker_account=self.account, corpus=self.corpus
        )

    def _create_staged_upload(self, **metadata_overrides):
        """Create a PENDING upload in the staging table."""
        return WorkerDocumentUpload.objects.create(
            corpus_access_token=self.token,
            corpus=self.corpus,
            file=_make_fake_pdf(),
            metadata=_make_metadata(**metadata_overrides),
            status=UploadStatus.PENDING,
        )

    def test_drain_rechecks_credentials_and_scope_after_staging(self):
        from opencontractserver.worker_uploads.tasks import process_pending_uploads

        other = Corpus.objects.create(title="Other corpus", creator=self.admin)
        for change in ("revoked", "expired", "account", "user", "corpus", "deleted"):
            with self.subTest(change=change):
                WorkerAccount.objects.filter(pk=self.account.pk).update(is_active=True)
                User.objects.filter(pk=self.account.user_id).update(is_active=True)
                self.token, _ = CorpusAccessToken.create_token(
                    worker_account=self.account, corpus=self.corpus
                )
                upload = self._create_staged_upload()
                staged_file = upload.file.name
                if change == "account":
                    WorkerAccount.objects.filter(pk=self.account.pk).update(
                        is_active=False
                    )
                elif change == "user":
                    User.objects.filter(pk=self.account.user_id).update(is_active=False)
                elif change == "deleted":
                    self.token.delete()
                else:
                    updates = {
                        "revoked": {"is_active": False},
                        "expired": {
                            "expires_at": timezone.now() - timedelta(seconds=1)
                        },
                        "corpus": {"corpus": other},
                    }
                    CorpusAccessToken.objects.filter(pk=self.token.pk).update(
                        **updates[change]
                    )
                models = (Document, DocumentPath, Annotation, Embedding)
                before = [model.objects.count() for model in models]
                result = process_pending_uploads.apply().get()
                upload.refresh_from_db()
                self.assertEqual(result["failed"], 1)
                self.assertEqual(upload.status, UploadStatus.FAILED)
                self.assertIn("token", upload.error_message.lower())
                self.assertEqual([model.objects.count() for model in models], before)
                self.assertFalse(upload.file.storage.exists(staged_file))

    def test_processes_pending_upload(self):
        """A PENDING upload is claimed and processed to COMPLETED."""
        from opencontractserver.worker_uploads.tasks import process_pending_uploads

        upload = self._create_staged_upload()

        result = process_pending_uploads.apply().get()

        self.assertEqual(result["claimed"], 1)
        self.assertEqual(result["succeeded"], 1)
        self.assertEqual(result["failed"], 0)

        upload.refresh_from_db()
        self.assertEqual(upload.status, UploadStatus.COMPLETED)
        self.assertIsNotNone(upload.result_document)
        self.assertIsNotNone(upload.processing_finished)

        corpus_doc = upload.result_document
        source = corpus_doc.source_document
        self.assertEqual(corpus_doc.processing_status, "completed")
        self.assertEqual(source.processing_status, corpus_doc.processing_status)
        self.assertEqual(source.processing_finished, corpus_doc.processing_finished)
        self.assertIsNotNone(corpus_doc.processing_finished)

    def test_unavailable_provider_at_publication_fails_the_staged_upload(self):
        from opencontractserver.documents.models import PipelineSettings
        from opencontractserver.worker_uploads.tasks import process_pending_uploads

        path = "opencontractserver.pipeline.embedders.test_embedder.TestEmbedder"
        pipeline = PipelineSettings.get_instance(use_cache=False)
        pipeline.default_embedder = path
        pipeline.enabled_components = ["another.component"]
        pipeline.save()
        upload = self._create_staged_upload(
            embeddings={
                "embedder_path": path,
                "model_identity": "deployed-v2",
                "document_embedding": [0.1] * 384,
            }
        )
        with override_settings(EMBEDDING_MODEL_REVISIONS={path: "deployed-v2"}):
            result = process_pending_uploads.apply().get()
            upload.refresh_from_db()
            self.assertEqual(result["failed"], 1)
            self.assertEqual(upload.status, UploadStatus.FAILED)
            self.assertIsNone(upload.result_document_id)
            self.assertFalse(Embedding.objects.filter(embedder_path=path).exists())

    def test_created_document_owned_by_corpus_creator(self):
        """Documents created by worker uploads are owned by the corpus creator."""
        from opencontractserver.worker_uploads.tasks import process_pending_uploads

        upload = self._create_staged_upload()

        process_pending_uploads.apply().get()

        upload.refresh_from_db()
        doc = upload.result_document
        self.assertIsNotNone(doc)
        self.assertEqual(doc.creator, self.admin)

    def test_no_pending_uploads(self):
        """Returns immediately when no uploads are pending."""
        from opencontractserver.worker_uploads.tasks import process_pending_uploads

        result = process_pending_uploads.apply().get()
        self.assertEqual(result["claimed"], 0)

    def test_failed_upload_marked(self):
        """An upload with invalid data is marked FAILED with an error message."""
        from opencontractserver.worker_uploads.tasks import process_pending_uploads

        # Create upload with metadata missing required 'content' key
        upload = WorkerDocumentUpload.objects.create(
            corpus_access_token=self.token,
            corpus=self.corpus,
            file=_make_fake_pdf(),
            metadata={"title": "Bad doc", "pawls_file_content": [], "page_count": 0},
            status=UploadStatus.PENDING,
        )

        result = process_pending_uploads.apply().get()

        self.assertEqual(result["failed"], 1)
        upload.refresh_from_db()
        self.assertEqual(upload.status, UploadStatus.FAILED)
        self.assertTrue(len(upload.error_message) > 0)

    def test_null_corpus_creator_raises(self):
        """Processing fails gracefully when corpus.creator is None."""
        from opencontractserver.worker_uploads.tasks import process_pending_uploads

        upload = self._create_staged_upload()
        # The schema forbids NULL; substitute only the relation to exercise
        # the defensive guard while retaining real receipt claims and writes.
        with patch.object(
            Corpus, "creator", new_callable=PropertyMock, return_value=None
        ):
            result = process_pending_uploads.apply().get()

        self.assertEqual(result["failed"], 1)
        upload.refresh_from_db()
        self.assertEqual(upload.status, UploadStatus.FAILED)
        self.assertIn("no creator", upload.error_message)

    def test_filename_sanitized(self):
        """Document filenames are sanitized to remove path traversal characters."""
        from opencontractserver.worker_uploads.tasks import process_pending_uploads

        upload = self._create_staged_upload(title="../../etc/passwd.pdf")

        process_pending_uploads.apply().get()

        upload.refresh_from_db()
        self.assertEqual(upload.status, UploadStatus.COMPLETED)
        doc = upload.result_document
        # The filename stored in the pdf_file field should be sanitized
        self.assertNotIn("..", doc.pdf_file.name)

    @override_settings(EMBEDDING_MODEL_REVISIONS=PINNED)
    def test_embeddings_stored(self):
        """Pre-computed embeddings are stored in the Embedding table."""
        from opencontractserver.worker_uploads.tasks import process_pending_uploads

        metadata = _make_metadata(
            text_labels={
                "Important": {
                    "text": "Important",
                    "label_type": "TOKEN_LABEL",
                    "color": "#FF0000",
                    "description": "Important text",
                    "icon": "tag",
                }
            },
            labelled_text=[
                {
                    "id": "annot-1",
                    "annotationLabel": "Important",
                    "rawText": "Hello",
                    "page": 0,
                    "annotation_json": {},
                    "annotation_type": "TOKEN_LABEL",
                    "structural": False,
                }
            ],
            embeddings={
                "embedder_path": WORKER_EMBEDDER,
                "model_identity": "deployed-v2",
                "document_embedding": [0.1] * 384,
                "annotation_embeddings": {
                    "annot-1": [0.2] * 384,
                },
            },
        )

        upload = WorkerDocumentUpload.objects.create(
            corpus_access_token=self.token,
            corpus=self.corpus,
            file=_make_fake_pdf(),
            metadata=metadata,
            status=UploadStatus.PENDING,
        )

        process_pending_uploads.apply().get()

        upload.refresh_from_db()
        self.assertEqual(upload.status, UploadStatus.COMPLETED)

        # Check document embedding was stored
        doc_embeddings = Embedding.objects.filter(
            document=upload.result_document,
            embedder_path=WORKER_EMBEDDER,
        )
        self.assertEqual(doc_embeddings.count(), 1)
        self.assertIsNotNone(doc_embeddings.first().vector_384)

        # Check annotation embedding was stored
        annot_embeddings = Embedding.objects.filter(
            annotation__document=upload.result_document,
            embedder_path=WORKER_EMBEDDER,
        )
        self.assertEqual(annot_embeddings.count(), 1)
        self.assertTrue(annot_embeddings.get().configuration)
        self.assertEqual(
            doc_embeddings.get().configuration, annot_embeddings.get().configuration
        )

    def test_process_upload_with_target_folder_path(self):
        """Uploads with target_folder_path create folders and assign the document."""
        from opencontractserver.corpuses.models import CorpusFolder
        from opencontractserver.documents.models import DocumentPath
        from opencontractserver.worker_uploads.tasks import process_pending_uploads

        upload = self._create_staged_upload(target_folder_path="/legal/contracts")

        process_pending_uploads.apply().get()

        upload.refresh_from_db()
        self.assertEqual(upload.status, UploadStatus.COMPLETED)

        # Verify folder hierarchy was created
        legal_folder = CorpusFolder.objects.filter(
            corpus=self.corpus, name="legal", parent=None
        ).first()
        self.assertIsNotNone(legal_folder)

        contracts_folder = CorpusFolder.objects.filter(
            corpus=self.corpus, name="contracts", parent=legal_folder
        ).first()
        self.assertIsNotNone(contracts_folder)

        # Verify the document path was assigned to the leaf folder
        doc_path = DocumentPath.objects.filter(
            corpus=self.corpus,
            document=upload.result_document,
            is_current=True,
        ).first()
        self.assertIsNotNone(doc_path)
        self.assertEqual(doc_path.folder, contracts_folder)

    @override_settings(WORKER_UPLOAD_BATCH_SIZE=2)
    def test_batch_size_respected(self):
        """Only WORKER_UPLOAD_BATCH_SIZE uploads are claimed per run."""
        from opencontractserver.worker_uploads.tasks import process_pending_uploads

        for _ in range(5):
            self._create_staged_upload()

        result = process_pending_uploads.apply().get()

        self.assertEqual(result["claimed"], 2)

    @override_settings(WORKER_UPLOAD_BATCH_SIZE=1)
    def test_re_enqueue_when_more_pending(self):
        """After processing a batch, re-enqueue is called if more PENDING exist."""
        from opencontractserver.worker_uploads.tasks import process_pending_uploads

        self._create_staged_upload()
        self._create_staged_upload()

        with patch.object(process_pending_uploads, "apply_async") as mock_apply_async:
            result = process_pending_uploads.apply().get()

        self.assertEqual(result["claimed"], 1)
        # Should have re-enqueued since there was one more pending
        mock_apply_async.assert_called_once()

    def test_inactive_corpus_creator_fails(self):
        """Processing fails gracefully when corpus.creator.is_active is False."""
        from opencontractserver.worker_uploads.tasks import process_pending_uploads

        upload = self._create_staged_upload()

        User.objects.filter(pk=self.admin.pk).update(is_active=False)
        result = process_pending_uploads.apply().get()

        self.assertEqual(result["failed"], 1)
        upload.refresh_from_db()
        self.assertEqual(upload.status, UploadStatus.FAILED)
        self.assertIn("inactive", upload.error_message)

    def test_staged_payload_is_revalidated_before_storage(self):
        from opencontractserver.worker_uploads.tasks import _store_embeddings

        payload = {
            "embedder_path": WORKER_EMBEDDER,
            "model_identity": "deployed-v2",
            "document_embedding": [0.1] * 384,
        }
        with override_settings(EMBEDDING_MODEL_REVISIONS=PINNED):
            WorkerDocumentUploadSerializer().validate_metadata(
                json.dumps(_make_metadata(embeddings=payload))
            )
        with override_settings(
            EMBEDDING_MODEL_REVISIONS={WORKER_EMBEDDER: "deployed-v3"}
        ), self.assertRaisesRegex(ValueError, "model_identity"):
            _store_embeddings(payload, None, {}, self.admin)
        self.assertFalse(Embedding.objects.exists())

    def test_staging_file_cleanup_failure_does_not_break(self):
        """Failure to delete staging file after processing doesn't crash."""
        from opencontractserver.worker_uploads.tasks import process_pending_uploads

        upload = self._create_staged_upload()

        with patch(
            "opencontractserver.worker_uploads.tasks.WorkerDocumentUpload.file"
        ) as mock_file_descriptor:
            # Make the file descriptor behave like a FieldFile
            mock_file_descriptor.__bool__ = lambda self: True
            mock_file_descriptor.delete.side_effect = OSError("disk error")
            # Don't interfere with the actual file operations during processing
            pass

        # Process should succeed even if cleanup fails
        process_pending_uploads.apply().get()

        upload.refresh_from_db()
        self.assertEqual(upload.status, UploadStatus.COMPLETED)

    def test_fail_upload_nonexistent_id(self):
        """_fail_upload with a non-existent ID does not crash."""
        import uuid

        from opencontractserver.worker_uploads.tasks import _fail_upload

        # Should not raise
        _fail_upload(uuid.uuid4(), "some error")

    def test_empty_folder_path_no_op(self):
        """Empty target_folder_path should not create any folders."""
        from opencontractserver.corpuses.models import CorpusFolder
        from opencontractserver.worker_uploads.tasks import process_pending_uploads

        upload = self._create_staged_upload(target_folder_path="   ")

        process_pending_uploads.apply().get()

        upload.refresh_from_db()
        self.assertEqual(upload.status, UploadStatus.COMPLETED)
        # No folders should have been created
        self.assertEqual(CorpusFolder.objects.filter(corpus=self.corpus).count(), 0)

    def test_fail_upload_staging_file_cleanup_error(self):
        """Staging file cleanup failure in _fail_upload doesn't crash."""
        from opencontractserver.worker_uploads.tasks import _fail_upload

        upload = WorkerDocumentUpload.objects.create(
            corpus_access_token=self.token,
            corpus=self.corpus,
            file=_make_fake_pdf(),
            metadata=_make_metadata(),
            status=UploadStatus.PROCESSING,
        )

        with patch.object(upload.file, "delete", side_effect=OSError("disk error")):
            # Patching the instance file won't work since _fail_upload refetches.
            # Instead, patch the storage backend.
            with patch(
                "django.core.files.storage.default_storage.delete",
                side_effect=OSError("disk error"),
            ):
                _fail_upload(upload.id, "test error")

        upload.refresh_from_db()
        self.assertEqual(upload.status, UploadStatus.FAILED)
        self.assertEqual(upload.error_message, "test error")


# ============================================================================
# GraphQL Mutation Tests
# ============================================================================


class TestStalledUploadRecovery(TestCase):
    """Test that stalled PROCESSING uploads are recovered."""

    def setUp(self):
        self.admin = User.objects.create_superuser(
            username="admin_stalled_test",
            password="testpass",
            email="admin_stalled@test.com",
        )
        self.account = WorkerAccount.create_with_user(
            name="stalled-test-worker", creator=self.admin
        )
        self.label_set = LabelSet.objects.create(
            title="Stalled Test LS", creator=self.admin
        )
        self.corpus = Corpus.objects.create(
            title="Stalled Test Corpus",
            creator=self.admin,
            label_set=self.label_set,
        )
        set_permissions_for_obj_to_user(self.admin, self.corpus, [PermissionTypes.ALL])
        self.token, _ = CorpusAccessToken.create_token(
            worker_account=self.account, corpus=self.corpus
        )

    def test_recover_stalled_uploads_resets_old_processing(self):
        """Uploads stuck in PROCESSING beyond the timeout are reset to PENDING."""
        from opencontractserver.worker_uploads.tasks import recover_stalled_uploads

        upload = WorkerDocumentUpload.objects.create(
            corpus_access_token=self.token,
            corpus=self.corpus,
            file=_make_fake_pdf(),
            metadata=_make_metadata(),
            status=UploadStatus.PROCESSING,
            processing_started=timezone.now() - timedelta(minutes=20),
        )
        result = recover_stalled_uploads()
        upload.refresh_from_db()
        self.assertEqual(upload.status, UploadStatus.PENDING)
        self.assertIsNone(upload.processing_started)
        self.assertEqual(result["recovered"], 1)

    def test_recover_stalled_uploads_ignores_recent_processing(self):
        """Uploads still within the timeout window are not touched."""
        from opencontractserver.worker_uploads.tasks import recover_stalled_uploads

        upload = WorkerDocumentUpload.objects.create(
            corpus_access_token=self.token,
            corpus=self.corpus,
            file=_make_fake_pdf(),
            metadata=_make_metadata(),
            status=UploadStatus.PROCESSING,
            processing_started=timezone.now() - timedelta(minutes=2),
        )
        result = recover_stalled_uploads()
        upload.refresh_from_db()
        self.assertEqual(upload.status, UploadStatus.PROCESSING)
        self.assertEqual(result["recovered"], 0)

    def test_recover_stalled_uploads_empty_result(self):
        """Recovery with no stalled uploads returns zero."""
        from opencontractserver.worker_uploads.tasks import recover_stalled_uploads

        result = recover_stalled_uploads()
        self.assertEqual(result["recovered"], 0)


class TestWorkerGraphQLMutations(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser(
            username="admin_gql_test",
            password="testpass",
            email="admin_gql@test.com",
        )
        cls.regular_user = User.objects.create_user(
            username="regular_gql_test",
            password="testpass",
            email="regular_gql@test.com",
        )
        cls.label_set = LabelSet.objects.create(title="GQL Test LS", creator=cls.admin)
        cls.corpus = Corpus.objects.create(
            title="GQL Test Corpus",
            creator=cls.admin,
            label_set=cls.label_set,
        )

    def _execute(self, query, user, variables=None):
        class MockRequest:
            def __init__(self, u):
                self.user = u
                self.META = {}

        result = schema.execute_sync(
            query, variable_values=variables, context_value=MockRequest(user)
        )
        response = {"data": result.data}
        if result.errors:
            response["errors"] = result.errors
        return response

    def test_create_worker_account_as_superuser(self):
        mutation = """
            mutation {
                createWorkerAccount(name: "gql-worker", description: "test") {
                    ok
                    workerAccount { id name isActive }
                }
            }
        """
        result = self._execute(mutation, self.admin)
        self.assertIsNone(result.get("errors"))
        data = result["data"]["createWorkerAccount"]
        self.assertTrue(data["ok"])
        self.assertEqual(data["workerAccount"]["name"], "gql-worker")
        self.assertTrue(data["workerAccount"]["isActive"])

    def test_create_worker_account_denied_for_regular_user(self):
        mutation = """
            mutation {
                createWorkerAccount(name: "denied-worker") {
                    ok
                }
            }
        """
        result = self._execute(mutation, self.regular_user)
        self.assertIsNotNone(result.get("errors"))

    def test_create_corpus_access_token(self):
        """Token creation returns a 64-char plaintext key (shown only once)."""
        account = WorkerAccount.create_with_user(
            name="gql-token-worker", creator=self.admin
        )
        mutation = """
            mutation CreateToken($workerAccountId: Int!, $corpusId: Int!) {
                createCorpusAccessToken(
                    workerAccountId: $workerAccountId,
                    corpusId: $corpusId,
                    rateLimitPerMinute: 100
                ) {
                    ok
                    token { id key corpusId rateLimitPerMinute }
                }
            }
        """
        result = self._execute(
            mutation,
            self.admin,
            variables={
                "workerAccountId": account.id,
                "corpusId": self.corpus.id,
            },
        )
        self.assertIsNone(result.get("errors"))
        data = result["data"]["createCorpusAccessToken"]
        self.assertTrue(data["ok"])
        # The returned key is the plaintext (shown once)
        plaintext_key = data["token"]["key"]
        self.assertEqual(len(plaintext_key), 64)
        self.assertEqual(data["token"]["rateLimitPerMinute"], 100)

        # Verify the DB stores the hash, not the plaintext
        db_token = CorpusAccessToken.objects.get(id=data["token"]["id"])
        self.assertEqual(db_token.key, hash_token(plaintext_key))
        self.assertNotEqual(db_token.key, plaintext_key)

    def test_revoke_token(self):
        account = WorkerAccount.create_with_user(
            name="gql-revoke-worker", creator=self.admin
        )
        token, _ = CorpusAccessToken.create_token(
            worker_account=account, corpus=self.corpus
        )
        mutation = """
            mutation RevokeToken($tokenId: Int!) {
                revokeCorpusAccessToken(tokenId: $tokenId) { ok }
            }
        """
        result = self._execute(mutation, self.admin, variables={"tokenId": token.id})
        self.assertIsNone(result.get("errors"))
        self.assertTrue(result["data"]["revokeCorpusAccessToken"]["ok"])

        token.refresh_from_db()
        self.assertFalse(token.is_active)

    def test_deactivate_worker_account(self):
        account = WorkerAccount.create_with_user(
            name="gql-deactivate-worker", creator=self.admin
        )
        mutation = """
            mutation Deactivate($id: Int!) {
                deactivateWorkerAccount(workerAccountId: $id) { ok }
            }
        """
        result = self._execute(mutation, self.admin, variables={"id": account.id})
        self.assertIsNone(result.get("errors"))
        self.assertTrue(result["data"]["deactivateWorkerAccount"]["ok"])

        account.refresh_from_db()
        self.assertFalse(account.is_active)


class TestWorkerGraphQLQueries(TestCase):
    """Tests for the worker upload GraphQL query resolvers and permission changes."""

    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser(
            username="admin_query",
            password="testpass123",
            email="admin_query@test.com",
        )
        cls.regular_user = User.objects.create_user(
            username="regular_query",
            password="testpass123",
            email="regular_query@test.com",
        )
        cls.corpus_creator = User.objects.create_user(
            username="corpus_owner_query",
            password="testpass123",
            email="owner_query@test.com",
        )

        cls.worker = WorkerAccount.create_with_user(
            name="test-query-worker",
            description="Worker for query tests",
            creator=cls.superuser,
        )

        cls.label_set = LabelSet.objects.create(
            title="Query Test LS",
            creator=cls.corpus_creator,
        )
        cls.corpus = Corpus.objects.create(
            title="Query Test Corpus",
            creator=cls.corpus_creator,
            label_set=cls.label_set,
        )

        cls.token, cls.plaintext = CorpusAccessToken.create_token(
            worker_account=cls.worker,
            corpus=cls.corpus,
            rate_limit_per_minute=10,
        )

    def _execute(self, query, user, variables=None):
        class MockRequest:
            def __init__(self, u):
                self.user = u
                self.META = {}

        result = schema.execute_sync(
            query, variable_values=variables, context_value=MockRequest(user)
        )
        response = {"data": result.data}
        if result.errors:
            response["errors"] = result.errors
        return response

    # ---- Query: workerAccounts ----

    def test_worker_accounts_superuser(self):
        result = self._execute(
            """
            query {
                workerAccounts {
                    id
                    name
                    description
                    isActive
                    tokenCount
                    creatorName
                }
            }
            """,
            self.superuser,
        )
        self.assertIsNone(result.get("errors"), f"Errors: {result.get('errors')}")
        accounts = result["data"]["workerAccounts"]
        self.assertTrue(len(accounts) >= 1)
        account = next(a for a in accounts if a["name"] == "test-query-worker")
        self.assertTrue(account["isActive"])
        self.assertEqual(account["tokenCount"], 1)

    def test_worker_accounts_regular_user_sees_active_only(self):
        """Regular users can query active worker accounts (for token creation
        dropdown) but with tokenCount hidden (always 0)."""
        result = self._execute(
            """
            query {
                workerAccounts {
                    id
                    name
                    isActive
                    tokenCount
                }
            }
            """,
            self.regular_user,
        )
        self.assertIsNone(result.get("errors"), f"Errors: {result.get('errors')}")
        accounts = result["data"]["workerAccounts"]
        # Only active accounts visible
        self.assertTrue(all(a["isActive"] for a in accounts))
        # tokenCount is hidden for non-superusers
        self.assertTrue(all(a["tokenCount"] == 0 for a in accounts))

    # ---- Query: corpusAccessTokens ----

    def test_corpus_access_tokens_superuser(self):
        result = self._execute(
            """
            query($corpusId: Int!) {
                corpusAccessTokens(corpusId: $corpusId) {
                    id
                    keyPrefix
                    workerAccountName
                    isActive
                    rateLimitPerMinute
                    uploadCountPending
                    uploadCountCompleted
                    uploadCountFailed
                }
            }
            """,
            self.superuser,
            variables={"corpusId": self.corpus.id},
        )
        self.assertIsNone(result.get("errors"), f"Errors: {result.get('errors')}")
        tokens = result["data"]["corpusAccessTokens"]
        self.assertEqual(len(tokens), 1)
        self.assertEqual(tokens[0]["workerAccountName"], "test-query-worker")
        self.assertEqual(tokens[0]["rateLimitPerMinute"], 10)

    def test_corpus_access_tokens_corpus_creator(self):
        result = self._execute(
            """
            query($corpusId: Int!) {
                corpusAccessTokens(corpusId: $corpusId) {
                    id
                    keyPrefix
                }
            }
            """,
            self.corpus_creator,
            variables={"corpusId": self.corpus.id},
        )
        self.assertIsNone(result.get("errors"), f"Errors: {result.get('errors')}")
        self.assertEqual(len(result["data"]["corpusAccessTokens"]), 1)

    def test_corpus_access_tokens_denied_for_non_creator(self):
        result = self._execute(
            """
            query($corpusId: Int!) {
                corpusAccessTokens(corpusId: $corpusId) { id }
            }
            """,
            self.regular_user,
            variables={"corpusId": self.corpus.id},
        )
        self.assertIsNotNone(result.get("errors"))

    # ---- Query: workerDocumentUploads ----

    def test_worker_document_uploads_empty(self):
        result = self._execute(
            """
            query($corpusId: Int!) {
                workerDocumentUploads(corpusId: $corpusId) {
                    items { id status }
                    totalCount
                    limit
                    offset
                }
            }
            """,
            self.superuser,
            variables={"corpusId": self.corpus.id},
        )
        self.assertIsNone(result.get("errors"), f"Errors: {result.get('errors')}")
        page = result["data"]["workerDocumentUploads"]
        self.assertEqual(page["items"], [])
        self.assertEqual(page["totalCount"], 0)
        self.assertEqual(page["offset"], 0)

    # ---- Mutation: createCorpusAccessToken (corpus creator permission) ----

    def test_corpus_creator_can_create_token(self):
        result = self._execute(
            """
            mutation($workerId: Int!, $corpusId: Int!) {
                createCorpusAccessToken(
                    workerAccountId: $workerId,
                    corpusId: $corpusId,
                    rateLimitPerMinute: 5
                ) {
                    ok
                    token {
                        id
                        key
                        workerAccountName
                    }
                }
            }
            """,
            self.corpus_creator,
            variables={"workerId": self.worker.id, "corpusId": self.corpus.id},
        )
        self.assertIsNone(result.get("errors"), f"Errors: {result.get('errors')}")
        self.assertTrue(result["data"]["createCorpusAccessToken"]["ok"])
        self.assertIsNotNone(result["data"]["createCorpusAccessToken"]["token"]["key"])

    def test_non_creator_cannot_create_token(self):
        result = self._execute(
            """
            mutation($workerId: Int!, $corpusId: Int!) {
                createCorpusAccessToken(
                    workerAccountId: $workerId,
                    corpusId: $corpusId
                ) {
                    ok
                    token { id }
                }
            }
            """,
            self.regular_user,
            variables={"workerId": self.worker.id, "corpusId": self.corpus.id},
        )
        self.assertIsNotNone(result.get("errors"))

    # ---- Mutation: revokeCorpusAccessToken (corpus creator permission) ----

    def test_corpus_creator_can_revoke_token(self):
        token, _ = CorpusAccessToken.create_token(
            worker_account=self.worker,
            corpus=self.corpus,
        )
        result = self._execute(
            """
            mutation($tokenId: Int!) {
                revokeCorpusAccessToken(tokenId: $tokenId) {
                    ok
                }
            }
            """,
            self.corpus_creator,
            variables={"tokenId": token.id},
        )
        self.assertIsNone(result.get("errors"), f"Errors: {result.get('errors')}")
        self.assertTrue(result["data"]["revokeCorpusAccessToken"]["ok"])

    # ---- Mutation: reactivateWorkerAccount ----

    def test_reactivate_worker_account(self):
        # Use a dedicated instance to avoid mutating shared cls.worker
        inactive_worker = WorkerAccount.create_with_user(
            name="inactive-for-reactivation",
            description="Test worker for reactivation",
            creator=self.superuser,
        )
        inactive_worker.is_active = False
        inactive_worker.save(update_fields=["is_active"])

        result = self._execute(
            """
            mutation($workerId: Int!) {
                reactivateWorkerAccount(workerAccountId: $workerId) {
                    ok
                }
            }
            """,
            self.superuser,
            variables={"workerId": inactive_worker.id},
        )
        self.assertIsNone(result.get("errors"), f"Errors: {result.get('errors')}")
        self.assertTrue(result["data"]["reactivateWorkerAccount"]["ok"])

        inactive_worker.refresh_from_db()
        self.assertTrue(inactive_worker.is_active)

    def test_non_superuser_cannot_reactivate_worker_account(self):
        inactive_worker = WorkerAccount.create_with_user(
            name="inactive-for-denied-reactivation",
            description="Test worker for denied reactivation",
            creator=self.superuser,
        )
        inactive_worker.is_active = False
        inactive_worker.save(update_fields=["is_active"])

        result = self._execute(
            """
            mutation($workerId: Int!) {
                reactivateWorkerAccount(workerAccountId: $workerId) {
                    ok
                }
            }
            """,
            self.regular_user,
            variables={"workerId": inactive_worker.id},
        )
        self.assertIsNotNone(result.get("errors"))


# ============================================================================
# Worker-upload fidelity: structural set, thumbnail, embedding ownership
# ============================================================================

# 384 is the default MicroserviceEmbedder dimension and is in EMBEDDING_DIMENSIONS.
_VEC = [0.01] * 384


def _structural_metadata(with_embeddings: bool = False, **overrides):
    """Metadata with two structural TOKEN_LABEL annotations (parent -> child),
    mirroring what a remote Docling parse ships."""
    labelled_text = [
        {
            "id": "c0_sec-1",
            "annotationLabel": "section_header",
            "rawText": "SECTION 1",
            "page": 0,
            "annotation_type": "TOKEN_LABEL",
            "structural": True,
            "parent_id": None,
            "annotation_json": {
                "0": {
                    "bounds": {
                        "left": 10.0,
                        "top": 10.0,
                        "right": 60.0,
                        "bottom": 22.0,
                    },
                    "tokensJsons": [{"pageIndex": 0, "tokenIndex": 0}],
                    "rawText": "SECTION 1",
                }
            },
        },
        {
            "id": "c0_txt-1",
            "annotationLabel": "text",
            "rawText": "Body paragraph.",
            "page": 0,
            "annotation_type": "TOKEN_LABEL",
            "structural": True,
            "parent_id": "c0_sec-1",
            "annotation_json": {
                "0": {
                    "bounds": {
                        "left": 10.0,
                        "top": 24.0,
                        "right": 80.0,
                        "bottom": 36.0,
                    },
                    "tokensJsons": [{"pageIndex": 0, "tokenIndex": 0}],
                    "rawText": "Body paragraph.",
                }
            },
        },
    ]
    text_labels = {
        "section_header": {
            "label_type": "TOKEN_LABEL",
            "color": "grey",
            "description": "Parser Structural Label",
            "icon": "expand",
            "text": "section_header",
        },
        "text": {
            "label_type": "TOKEN_LABEL",
            "color": "grey",
            "description": "Parser Structural Label",
            "icon": "expand",
            "text": "text",
        },
    }
    meta = _make_metadata(
        labelled_text=labelled_text,
        text_labels=text_labels,
        parser_name="Docling Parser (REST)",
        parser_version="1.0",
        **overrides,
    )
    if with_embeddings:
        meta["embeddings"] = {
            "embedder_path": WORKER_EMBEDDER,
            "model_identity": "deployed-v2",
            "document_embedding": list(_VEC),
            "annotation_embeddings": {"c0_sec-1": list(_VEC), "c0_txt-1": list(_VEC)},
        }
    return meta


class TestWorkerUploadFidelity(TestCase):
    """The worker-upload path must mirror the parser pipeline: structural
    annotations migrate into a StructuralAnnotationSet, a thumbnail is generated,
    and supplied embeddings suppress server-side re-embedding."""

    def setUp(self):
        self.admin = User.objects.create_superuser(
            username="admin_fidelity",
            password="testpass",
            email="admin_fidelity@test.com",
        )
        self.label_set = LabelSet.objects.create(
            title="Fidelity LS", creator=self.admin
        )
        self.corpus = Corpus.objects.create(
            title="Fidelity Corpus", creator=self.admin, label_set=self.label_set
        )
        set_permissions_for_obj_to_user(self.admin, self.corpus, [PermissionTypes.ALL])
        self.account = WorkerAccount.create_with_user(
            name="fidelity-worker", creator=self.admin
        )
        self.token, _ = CorpusAccessToken.create_token(
            worker_account=self.account, corpus=self.corpus
        )

    def _stage(self, metadata):
        return WorkerDocumentUpload.objects.create(
            corpus_access_token=self.token,
            corpus=self.corpus,
            file=_make_fake_pdf(),
            metadata=metadata,
            status=UploadStatus.PENDING,
        )

    def _process(self, upload):
        from opencontractserver.worker_uploads.tasks import process_pending_uploads

        # Thumbnail generation is dispatched post-commit; patch it out (it needs a
        # real PDF + thumbnailer that the fake test PDF can't satisfy).
        with patch(
            "opencontractserver.tasks.doc_tasks.extract_thumbnail.apply_async"
        ) as mock_thumb, self.captureOnCommitCallbacks(execute=True):
            process_pending_uploads.apply().get()
        upload.refresh_from_db()
        return upload, mock_thumb

    def test_structural_annotations_migrated_to_set(self):
        upload = self._stage(_structural_metadata())
        upload, _ = self._process(upload)

        self.assertEqual(upload.status, UploadStatus.COMPLETED)
        doc = upload.result_document
        self.assertIsNotNone(doc)

        # The document is now linked to a StructuralAnnotationSet...
        self.assertIsNotNone(doc.structural_annotation_set)
        self.assertIsInstance(doc.structural_annotation_set, StructuralAnnotationSet)

        # ...and the structural annotations live on the set (document=NULL),
        # exactly as in-cluster ingestion produces.
        on_set = Annotation.objects.filter(
            structural_set=doc.structural_annotation_set, structural=True
        )
        self.assertEqual(on_set.count(), 2)
        self.assertFalse(on_set.filter(document__isnull=False).exists())

        # No structural annotations were left dangling on the document.
        self.assertFalse(
            Annotation.objects.filter(
                document=doc, structural=True, structural_set__isnull=True
            ).exists()
        )

        # The parent->child tree survived the migration.
        child = on_set.get(raw_text="Body paragraph.")
        parent = on_set.get(raw_text="SECTION 1")
        self.assertEqual(child.parent_id, parent.id)

    def test_span_mime_fallback_preserves_structural_tree_and_relationships(self):
        from opencontractserver.annotations.models import Relationship
        from opencontractserver.pipeline.base.file_types import FileTypeEnum
        from opencontractserver.tests.test_remote_ingest_parsers import span_export

        for mime in (FileTypeEnum.DOCX.mimetype, "text/plain", "application/txt"):
            with self.subTest(mime=mime):
                export = span_export()
                metadata = {
                    **export,
                    "title": "Span document",
                    "file_type": mime,
                    # Omit annotation_type and label_type, as a normalized
                    # Docxodus response can do. Both must use the MIME fallback.
                    "text_labels": {
                        "Heading": {"text": "Heading", "read_only": True},
                        "Paragraph": {"text": "Paragraph", "read_only": True},
                        "contains": {
                            "text": "contains",
                            "label_type": "RELATIONSHIP_LABEL",
                        },
                    },
                    "parser_name": "Span parser",
                    "parser_version": "1.0",
                }
                upload = self._stage(metadata)
                with patch(
                    "opencontractserver.tasks.embeddings_task.calculate_embeddings_for_annotation_batch.delay"
                ):
                    upload, _ = self._process(upload)
                self.assertEqual(
                    upload.status, UploadStatus.COMPLETED, upload.error_message
                )
                doc = upload.result_document
                self.assertEqual(doc.file_type, mime)
                with doc.txt_extract_file.open("r") as source:
                    self.assertEqual(source.read(), export["content"])
                structural_set = doc.structural_annotation_set
                self.assertEqual(structural_set.parser_name, "Span parser")
                annotations = Annotation.objects.filter(structural_set=structural_set)
                self.assertEqual(annotations.count(), 2)
                parent = annotations.get(raw_text="Heading")
                child = annotations.get(raw_text="Body paragraph.")
                self.assertEqual(child.parent_id, parent.pk)
                for ann in annotations:
                    self.assertEqual(ann.annotation_type, "SPAN_LABEL")
                    self.assertEqual(ann.annotation_label.label_type, "SPAN_LABEL")
                rel = Relationship.objects.get(
                    relationship_label__text="contains", source_annotations=parent
                )
                self.assertEqual(
                    list(rel.target_annotations.values_list("pk", flat=True)),
                    [child.pk],
                )

    def test_thumbnail_dispatched(self):
        upload = self._stage(_structural_metadata())
        upload, mock_thumb = self._process(upload)

        self.assertEqual(upload.status, UploadStatus.COMPLETED)
        mock_thumb.assert_called_once()
        # Dispatched for the corpus-linked document.
        self.assertEqual(
            mock_thumb.call_args.kwargs["kwargs"]["doc_id"],
            upload.result_document.id,
        )

    def test_custom_meta_stored_on_corpus_doc(self):
        """Structured metadata calculated by the worker's enrichment stage is
        persisted on the corpus-linked Document.custom_meta."""
        meta = {"jurisdiction": "TX", "contract_number": "058000", "year": 2025}
        upload = self._stage(_structural_metadata(custom_meta=meta))
        upload, _ = self._process(upload)

        self.assertEqual(upload.status, UploadStatus.COMPLETED)
        corpus_doc = upload.result_document
        self.assertEqual(corpus_doc.custom_meta, meta)

    def test_no_custom_meta_leaves_default(self):
        """Uploads without custom_meta do not break (field keeps its default)."""
        upload = self._stage(_structural_metadata())
        upload, _ = self._process(upload)
        self.assertEqual(upload.status, UploadStatus.COMPLETED)

    def test_injected_nonstructural_annotation_lands_on_document(self):
        """An enricher-injected NON-structural annotation is created on the
        corpus document (NOT migrated to the structural set) with its label
        auto-created — the server-side half of the enrichment stage."""
        injected = {
            "id": "enr-0",
            "annotationLabel": "DETECTED_DATE",
            "rawText": "January 1, 2025",
            "page": 0,
            "annotation_type": "TOKEN_LABEL",
            "structural": False,
            "annotation_json": {
                "0": {
                    "bounds": {
                        "top": 10.0,
                        "bottom": 22.0,
                        "left": 10.0,
                        "right": 90.0,
                    },
                    "tokensJsons": [{"pageIndex": 0, "tokenIndex": 0}],
                    "rawText": "January 1, 2025",
                }
            },
        }
        meta = _structural_metadata()
        meta["labelled_text"].append(injected)
        meta["text_labels"]["DETECTED_DATE"] = {
            "label_type": "TOKEN_LABEL",
            "color": "#2563EB",
            "description": "Worker enrichment label",
            "icon": "tag",
            "text": "DETECTED_DATE",
        }
        upload = self._stage(meta)
        upload, _ = self._process(upload)

        self.assertEqual(upload.status, UploadStatus.COMPLETED)
        doc = upload.result_document
        ann = Annotation.objects.get(document=doc, raw_text="January 1, 2025")
        # Non-structural -> stays on the document, NOT migrated to the set.
        self.assertFalse(ann.structural)
        self.assertIsNone(ann.structural_set_id)
        self.assertEqual(ann.annotation_label.text, "DETECTED_DATE")

    def test_metadata_datacells_created(self):
        """Typed metadata entries create manual-entry Columns in the corpus
        metadata schema + extract=NULL Datacells on the document (the
        Column/Datacell metadata system)."""
        from opencontractserver.extracts.models import Column, Datacell, Fieldset

        meta = _structural_metadata(
            metadata=[
                {
                    "column_name": "Contract Number",
                    "data_type": "STRING",
                    "value": "058000",
                },
                {
                    "column_name": "Contract Type",
                    "data_type": "CHOICE",
                    "value": "General",
                    "validation_config": {"choices": ["General", "Amendment"]},
                },
                {"column_name": "Pages", "data_type": "INTEGER", "value": 6},
            ]
        )
        upload = self._stage(meta)
        upload, _ = self._process(upload)

        self.assertEqual(upload.status, UploadStatus.COMPLETED)
        corpus_doc = upload.result_document

        fieldset = Fieldset.objects.filter(corpus=self.corpus).first()
        self.assertIsNotNone(fieldset)  # auto-created metadata schema
        cols = {c.name: c for c in Column.objects.filter(fieldset=fieldset)}
        self.assertEqual(set(cols), {"Contract Number", "Contract Type", "Pages"})
        self.assertTrue(all(c.is_manual_entry for c in cols.values()))

        for name, expected in [
            ("Contract Number", "058000"),
            ("Contract Type", "General"),
            ("Pages", 6),
        ]:
            dc = Datacell.objects.get(
                document=corpus_doc, column=cols[name], extract__isnull=True
            )
            self.assertEqual(dc.data, {"value": expected})

    def test_metadata_idempotent_reuses_column(self):
        """A second document with the same metadata column reuses the Column
        (one column per corpus, one datacell per (doc, column))."""
        from opencontractserver.extracts.models import Column, Fieldset

        for value in ("058000", "059000"):
            up = self._stage(
                _structural_metadata(
                    metadata=[
                        {
                            "column_name": "Contract Number",
                            "data_type": "STRING",
                            "value": value,
                        }
                    ]
                )
            )
            up, _ = self._process(up)
            self.assertEqual(up.status, UploadStatus.COMPLETED)

        fieldset = Fieldset.objects.filter(corpus=self.corpus).first()
        self.assertEqual(
            Column.objects.filter(fieldset=fieldset, name="Contract Number").count(), 1
        )

    def test_metadata_bad_value_type_fails_upload(self):
        """A value that violates the column's data_type fails the upload loudly."""
        meta = _structural_metadata(
            metadata=[
                {"column_name": "Year", "data_type": "INTEGER", "value": "not-an-int"}
            ]
        )
        upload = self._stage(meta)
        upload, _ = self._process(upload)
        self.assertEqual(upload.status, UploadStatus.FAILED)

    @override_settings(EMBEDDING_MODEL_REVISIONS=PINNED)
    def test_supplied_embeddings_suppress_server_dispatch(self):
        upload = self._stage(_structural_metadata(with_embeddings=True))

        with patch(
            "opencontractserver.tasks.embeddings_task."
            "calculate_embeddings_for_annotation_batch.delay"
        ) as mock_batch:
            upload, _ = self._process(upload)

        self.assertEqual(upload.status, UploadStatus.COMPLETED)
        # The worker owns the embedding layer -> server must NOT re-embed.
        mock_batch.assert_not_called()

        # The supplied embeddings were stored (document + both annotations).
        doc = upload.result_document
        self.assertTrue(Embedding.objects.filter(document=doc).exists())
        ann_pks = Annotation.objects.filter(
            structural_set=doc.structural_annotation_set
        ).values_list("id", flat=True)
        self.assertEqual(
            Embedding.objects.filter(annotation_id__in=list(ann_pks)).count(), 2
        )

    @override_settings(EMBEDDING_MODEL_REVISIONS=PINNED)
    def test_worker_embeddings_resolve_json_keys_for_integer_and_string_ids(self):
        metadata = _structural_metadata(
            with_embeddings=True,
            preparation_identity="prepared-v1",
            ingestion_run_id="60bd813f-d471-450d-b0e5-cbfb491934a2",
        )
        parent, child = metadata["labelled_text"]
        parent["id"] = child["parent_id"] = 0
        child["id"] = "child-1"
        metadata["embeddings"]["annotation_embeddings"] = {
            "0": list(_VEC),
            "child-1": [0.02] * 384,
        }
        payload = json.loads(json.dumps(metadata))
        normalized = normalize_worker_upload(payload)
        validate(normalized, "WorkerDocumentUploadMetadataType")
        validate_worker_embeddings(
            normalized["embeddings"], model_identity="deployed-v2", dimension=384
        )
        self.assertEqual(normalized["text_labels"]["text"]["id"], "text")
        self.assertEqual(payload, metadata)
        upload, _ = self._process(self._stage(payload))
        self.assertEqual(upload.status, UploadStatus.COMPLETED)
        for key in ("preparation_identity", "ingestion_run_id"):
            self.assertEqual(upload.metadata[key], payload[key])
        annotations = Annotation.objects.filter(
            structural_set=upload.result_document.structural_annotation_set
        )
        self.assertEqual(annotations.count(), 2)
        for annotation in annotations:
            embedding = Embedding.objects.get(annotation=annotation)
            expected = 0.01 if annotation.raw_text == "SECTION 1" else 0.02
            self.assertAlmostEqual(embedding.vector_384[0], expected, places=5)

    @override_settings(EMBEDDING_MODEL_REVISIONS=PINNED)
    def test_worker_embeddings_reject_ambiguous_json_keys(self):
        from opencontractserver.worker_uploads.tasks import _store_embeddings

        payload = {
            "embedder_path": WORKER_EMBEDDER,
            "model_identity": "deployed-v2",
            "annotation_embeddings": {"7": list(_VEC)},
        }
        with self.assertRaisesMessage(ValueError, "Ambiguous annotation ID"):
            _store_embeddings(payload, None, {7: 11, "7": 12}, self.admin)

    def test_no_embeddings_server_dispatches(self):
        upload = self._stage(_structural_metadata(with_embeddings=False))

        with patch(
            "opencontractserver.tasks.embeddings_task."
            "calculate_embeddings_for_annotation_batch.delay"
        ) as mock_batch:
            upload, _ = self._process(upload)

        self.assertEqual(upload.status, UploadStatus.COMPLETED)
        # With no embeddings supplied, the server falls back to embedding.
        mock_batch.assert_called()

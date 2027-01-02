import hashlib
import secrets
import uuid
from datetime import datetime, timedelta
from typing import Any, Optional

from django.contrib.auth import get_user_model
from django.db import models
from django.utils import timezone

from opencontractserver.shared.utils import calc_oc_file_path
from opencontractserver.types.enums import PermissionTypes

User = get_user_model()

TOKEN_KEY_LENGTH = 64  # 256-bit random hex token
TOKEN_HASH_LENGTH = 64  # SHA-256 hex digest length


def _generate_token_key() -> str:
    """Generate a cryptographically random token key (plaintext).

    Referenced by migration 0001_initial as a field default. Not used at
    runtime — all token creation goes through CorpusAccessToken.create_token()
    which hashes before storage. Do not remove: the migration import will break.
    """
    return secrets.token_hex(TOKEN_KEY_LENGTH // 2)


def hash_token(plaintext: str) -> str:
    """One-way SHA-256 hash of a plaintext token for secure storage."""
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


def _upload_staging_path(instance: Any, filename: str) -> str:
    return calc_oc_file_path(instance, filename, "worker_uploads/staging")


class WorkerAccount(models.Model):
    """
    Service account for external document processing workers.

    Each WorkerAccount has an auto-created Django User for permission
    compatibility with the existing object-permission-based permission system.
    The linked User is created with an unusable password and is_staff=False.
    """

    name = models.CharField(
        max_length=255,
        unique=True,
        help_text="Human-readable name for this worker account.",
    )
    description = models.TextField(
        blank=True,
        default="",
        help_text="Description of what this worker does.",
    )
    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name="worker_account",
        help_text="Auto-created Django User for permission compatibility.",
    )
    is_active = models.BooleanField(
        default=True,
        db_index=True,
        help_text="Inactive accounts cannot authenticate.",
    )
    creator = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name="created_worker_accounts",
        help_text="Admin who created this worker account.",
    )
    created = models.DateTimeField(default=timezone.now, db_index=True)
    modified = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created"]

    def __str__(self) -> str:
        status = "active" if self.is_active else "inactive"
        return f"WorkerAccount({self.name}, {status})"

    @classmethod
    def create_with_user(
        cls,
        *,
        name: str,
        description: str = "",
        creator: Optional[Any] = None,
    ) -> "WorkerAccount":
        """
        Create a WorkerAccount with an auto-generated Django User.

        The User is created with:
        - username: worker_<uuid> (guaranteed unique)
        - unusable password (no login possible)
        - is_staff=False, is_superuser=False

        Runs inside transaction.atomic() so the User is rolled back if
        WorkerAccount creation fails (no orphaned users).

        Raises:
            ValueError: If a WorkerAccount with the given name already exists.
        """
        from django.db import IntegrityError, transaction

        with transaction.atomic():
            if cls.objects.filter(name=name).exists():
                raise ValueError(f"WorkerAccount with name '{name}' already exists.")

            username = f"worker_{uuid.uuid4().hex[:12]}"
            user = User.objects.create_user(
                username=username,
                email=f"{username}@workers.internal",
                password=None,  # create_user(password=None) sets unusable password
                is_staff=False,
                is_superuser=False,
            )

            try:
                return cls.objects.create(
                    name=name,
                    description=description,
                    user=user,
                    creator=creator,
                )
            except IntegrityError:
                raise ValueError(f"WorkerAccount with name '{name}' already exists.")


class CorpusAccessToken(models.Model):
    """
    Scoped access token granting a WorkerAccount upload access to a specific corpus.

    Tokens are long-lived (configurable expiry) and can be revoked individually.
    Each token is scoped to exactly one corpus. Create multiple tokens for
    multi-corpus access.

    Security: Only the SHA-256 hash of the token is stored. The plaintext is
    returned once at creation via ``create_token()`` and cannot be recovered.
    Authentication hashes the incoming key and performs a constant-time lookup.
    """

    key = models.CharField(
        max_length=TOKEN_HASH_LENGTH,
        unique=True,
        db_index=True,
        help_text="SHA-256 hash of the access token. Plaintext shown only once at creation.",
    )
    # Short prefix for admin identification (first 8 chars of plaintext)
    key_prefix = models.CharField(
        max_length=8,
        blank=True,
        default="",
        help_text="First 8 characters of the plaintext token for admin identification.",
    )
    worker_account = models.ForeignKey(
        WorkerAccount,
        on_delete=models.CASCADE,
        related_name="access_tokens",
        help_text="Worker account this token belongs to.",
    )
    corpus = models.ForeignKey(
        "corpuses.Corpus",
        on_delete=models.CASCADE,
        related_name="worker_access_tokens",
        help_text="Corpus this token grants upload access to.",
    )
    expires_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        help_text="Token expiry. Null means no expiry.",
    )
    is_active = models.BooleanField(
        default=True,
        db_index=True,
        help_text="Revoked tokens have is_active=False.",
    )
    issued_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="Who made this token. Empty for tokens from before this was kept.",
    )
    rate_limit_per_minute = models.PositiveIntegerField(
        default=0,
        help_text="Max uploads per minute. 0 means unlimited.",
    )
    # Capability gate, DEFAULT FALSE on purpose: authority-section push can
    # create/version-up documents and trigger relink sweeps that touch other
    # corpora citing the bootstrapped keys — a strictly larger blast radius
    # than plain document upload. Tokens minted before this field existed (or
    # without the explicit flag) must NOT gain it silently.
    can_push_authority_sections = models.BooleanField(
        default=False,
        help_text=(
            "Whether this token may push authority-section batches "
            "(bootstrap_authority_corpus) in addition to plain document uploads."
        ),
    )
    created = models.DateTimeField(default=timezone.now, db_index=True)
    modified = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created"]
        indexes = [
            models.Index(fields=["worker_account", "corpus"]),
            models.Index(fields=["is_active", "expires_at"]),
        ]

    def __str__(self) -> str:
        status = "active" if self.is_active else "revoked"
        prefix = f"{self.key_prefix}..." if self.key_prefix else "???"
        return (
            f"CorpusAccessToken({prefix}, "
            f"worker={self.worker_account.name}, "
            f"corpus={self.corpus_id}, {status})"
        )

    @classmethod
    def create_token(
        cls,
        *,
        worker_account: WorkerAccount,
        corpus: Any,
        expires_at: Optional[datetime] = None,
        rate_limit_per_minute: int = 0,
        is_active: bool = True,
        can_push_authority_sections: bool = False,
        issued_by: Any = None,
    ) -> tuple["CorpusAccessToken", str]:
        """
        Create a new token, storing only the SHA-256 hash.

        Returns:
            Tuple of (token_instance, plaintext_key). The plaintext is shown
            only once — it cannot be recovered from the stored hash.
        """
        plaintext = _generate_token_key()
        token = cls.objects.create(
            key=hash_token(plaintext),
            key_prefix=plaintext[:8],
            worker_account=worker_account,
            corpus=corpus,
            expires_at=expires_at,
            rate_limit_per_minute=rate_limit_per_minute,
            is_active=is_active,
            can_push_authority_sections=can_push_authority_sections,
            issued_by=issued_by,
        )
        return token, plaintext

    def audit_detail(self) -> dict[str, Any]:
        """What an entry in the audit trail says about it. Names stay when rows go."""
        detail: dict[str, Any] = {"token_id": self.pk, "token": self.key_prefix}
        if self.issued_by is not None:
            detail["issued_by_id"] = self.issued_by.pk
            detail["issued_by"] = str(self.issued_by)
        return detail

    def has_spent(self, receipts: models.QuerySet[Any]) -> bool:
        """Whether this token has made as many ``receipts`` in a minute as it may."""
        recent = receipts.filter(
            corpus_access_token=self, created__gte=timezone.now() - timedelta(minutes=1)
        )
        return 0 < self.rate_limit_per_minute <= recent.count()

    REVOKED = "Token has been revoked."
    ACCOUNT_INACTIVE = "Worker account is inactive."
    EXPIRED = "Token has expired."
    ISSUER_LEFT = "Token is no longer valid."

    def why_invalid(self) -> str:
        """Why this token opens nothing at the moment, or ``""``.

        It works for as long as whoever issued it could issue it: the owner of the corpus,
        or a superuser. Tokens from before the issuer was kept have none to ask about.
        A legal hold makes no difference here, because reading goes on. ``worker_may``
        asks about holds, and about walls around the worker.

        Reads ``worker_account__user``, ``issued_by`` and ``corpus``. Select them along
        with the token.
        """
        from opencontractserver.shared.services.base import BaseService

        if not self.is_active:
            return self.REVOKED
        if not self.worker_account.is_active or not self.worker_account.user.is_active:
            return self.ACCOUNT_INACTIVE
        if self.expires_at and timezone.now() >= self.expires_at:
            return self.EXPIRED
        if self.issued_by is not None and not BaseService.owns(
            self.issued_by,
            self.corpus,
            PermissionTypes.READ,
            admins=True,
            attempt=False,
        ):
            return self.ISSUER_LEFT
        return ""

    @property
    def is_valid(self) -> bool:
        return not self.why_invalid()


class UploadStatus(models.TextChoices):
    PENDING = "PENDING", "Pending"
    PROCESSING = "PROCESSING", "Processing"
    COMPLETED = "COMPLETED", "Completed"
    FAILED = "FAILED", "Failed"


class WorkerDocumentUpload(models.Model):
    """
    Staging table for worker document uploads.

    Uploads are written here by the REST endpoint and drained by a batch
    processor Celery task. This database-backed queue avoids Redis saturation
    when handling millions of uploads.

    The batch processor uses SELECT ... FOR UPDATE SKIP LOCKED to allow
    concurrent processing without conflicts.
    """

    ingestion_run = models.ForeignKey(
        "worker_uploads.IngestionRun",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="uploads",
    )
    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
    )
    corpus_access_token = models.ForeignKey(
        CorpusAccessToken,
        on_delete=models.SET_NULL,
        null=True,
        related_name="uploads",
        help_text="Token used for this upload.",
    )
    worker_account = models.ForeignKey(
        WorkerAccount,
        on_delete=models.CASCADE,
        null=True,
        help_text="Stable receipt owner across token rotation.",
    )
    client_key = models.CharField(max_length=128, null=True, blank=True)
    payload_digest = models.CharField(max_length=64, blank=True, default="")
    processing_token = models.UUIDField(null=True)
    processing_attempts = models.PositiveIntegerField(default=0)
    error_history = models.JSONField(default=list)
    corpus = models.ForeignKey(
        "corpuses.Corpus",
        on_delete=models.CASCADE,
        related_name="worker_uploads",
        help_text="Target corpus for this upload.",
    )
    status = models.CharField(
        max_length=20,
        choices=UploadStatus.choices,
        default=UploadStatus.PENDING,
        db_index=True,
    )
    file = models.FileField(
        upload_to=_upload_staging_path,
        help_text="The uploaded document file.",
    )
    metadata = models.JSONField(
        default=dict,
        help_text="JSON payload with annotations, embeddings, labels, and target path.",
    )
    error_message = models.TextField(
        blank=True,
        default="",
        help_text="Error details if processing failed.",
    )
    result_document = models.ForeignKey(
        "documents.Document",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="worker_upload_records",
        help_text="The Document created after successful processing.",
    )
    created = models.DateTimeField(default=timezone.now, db_index=True)
    processing_started = models.DateTimeField(null=True, blank=True)
    processing_finished = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["created"]
        constraints = [
            models.UniqueConstraint(
                fields=["worker_account", "corpus", "client_key"],
                condition=models.Q(client_key__isnull=False),
                name="unique_worker_upload_client_key",
            )
        ]
        indexes = [
            models.Index(fields=["status", "created"]),
            models.Index(fields=["corpus", "status"]),
        ]

    def __str__(self) -> str:
        return f"WorkerDocumentUpload({self.id}, {self.status})"


class WorkerAuthoritySectionBatch(models.Model):
    """Staging table for authority-section spec payloads pushed by harvesters.

    Same drain pattern as WorkerDocumentUpload (202 at the endpoint, batch
    processor with SELECT ... FOR UPDATE SKIP LOCKED), but the payload is a
    parse_section_spec-shaped JSON document ({"sections": [...],
    "equivalences": [...]}) bound for bootstrap_authority_corpus rather than
    a file bound for the parser pipeline.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    corpus_access_token = models.ForeignKey(
        CorpusAccessToken,
        on_delete=models.SET_NULL,
        null=True,
        related_name="section_batches",
        help_text="Token used for this batch.",
    )
    corpus = models.ForeignKey(
        "corpuses.Corpus",
        on_delete=models.CASCADE,
        related_name="worker_section_batches",
        help_text="Authority corpus this batch bootstraps into.",
    )
    status = models.CharField(
        max_length=20,
        choices=UploadStatus.choices,
        default=UploadStatus.PENDING,
        db_index=True,
    )
    payload = models.JSONField(
        help_text="Section-spec payload: {'sections': [...], 'equivalences': [...]}.",
    )
    report = models.JSONField(
        default=dict,
        help_text="Bootstrap + equivalence outcome counts after processing.",
    )
    error_message = models.TextField(blank=True, default="")
    created = models.DateTimeField(default=timezone.now, db_index=True)
    processing_started = models.DateTimeField(null=True, blank=True)
    processing_finished = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["created"]
        indexes = [
            models.Index(fields=["status", "created"]),
            models.Index(fields=["corpus", "status"]),
        ]

    def __str__(self) -> str:
        return f"WorkerAuthoritySectionBatch({self.id}, {self.status})"


from .run_models import (  # noqa: E402,F401
    IngestionOperation,
    IngestionReservation,
    IngestionRun,
    IngestionRunEvent,
)

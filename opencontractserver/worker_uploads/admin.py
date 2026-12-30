from django.contrib import admin

from opencontractserver.shared.admin import SuperusersOnly
from opencontractserver.worker_uploads.models import (
    CorpusAccessToken,
    WorkerAccount,
    WorkerAuthoritySectionBatch,
    WorkerDocumentUpload,
)


@admin.register(WorkerAccount)
class WorkerAccountAdmin(SuperusersOnly, admin.ModelAdmin):
    """Workers upload under this account, whoever holds the token."""

    list_display = ("name", "is_active", "user", "creator", "created")
    list_filter = ("is_active",)
    search_fields = ("name", "user__username")
    readonly_fields = ("created", "modified")
    raw_id_fields = ("user", "creator")


@admin.register(CorpusAccessToken)
class CorpusAccessTokenAdmin(SuperusersOnly, admin.ModelAdmin):
    """A token opens the corpus that it names. Owners manage theirs in the app."""

    list_display = (
        "id",
        "key_prefix",
        "worker_account",
        "corpus",
        "issued_by",
        "is_active",
        "expires_at",
        "rate_limit_per_minute",
        "created",
    )
    list_filter = ("is_active",)
    search_fields = ("worker_account__name", "key_prefix")
    readonly_fields = ("key", "key_prefix", "issued_by", "created", "modified")
    raw_id_fields = ("worker_account", "corpus")


@admin.register(WorkerDocumentUpload)
class WorkerDocumentUploadAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "corpus",
        "status",
        "created",
        "processing_started",
        "processing_finished",
    )
    list_filter = ("status", "corpus")
    # UUID search via LIKE is slow; use list_filter for corpus/status instead.
    search_fields = ()
    readonly_fields = (
        "id",
        "created",
        "processing_started",
        "processing_finished",
    )
    raw_id_fields = ("corpus_access_token", "corpus", "result_document")


@admin.register(WorkerAuthoritySectionBatch)
class WorkerAuthoritySectionBatchAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "corpus",
        "status",
        "created",
        "processing_started",
        "processing_finished",
    )
    list_filter = ("status", "corpus")
    # UUID search via LIKE is slow; use list_filter for corpus/status instead.
    search_fields = ()
    readonly_fields = (
        "id",
        "created",
        "processing_started",
        "processing_finished",
    )
    raw_id_fields = ("corpus_access_token", "corpus")

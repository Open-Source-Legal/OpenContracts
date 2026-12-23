"""Deep Research Report models.

A ``ResearchReport`` is a long-lived, autonomous research job: a Celery
worker drives a corpus-scoped PydanticAI agent with read-only retrieval
tools until it produces a Markdown report with grounded citations.

v1 is creator-only — no sharing, no ``is_public`` semantics — and a report
closes while its creator cannot read the corpus it quotes. ``BaseOCModel``
gives us ``is_public`` for free; the manager simply ignores it for
visibility purposes.
"""

from __future__ import annotations

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.postgres.indexes import GinIndex
from django.db import models
from django.db.models import Q
from django.utils.text import slugify

from opencontractserver.research.constants import DEFAULT_MAX_STEPS_FALLBACK
from opencontractserver.shared.db_portability import ArrayField
from opencontractserver.shared.Managers import BaseVisibilityManager
from opencontractserver.shared.Models import BaseOCModel
from opencontractserver.shared.user_can_mixin import resolve_user_for_user_can
from opencontractserver.types.enums import JobStatus

User = get_user_model()


class ResearchReportQuerySet(models.QuerySet):
    """Creator-only visibility for v1, while the creator can read the sources.

    A future v2 will widen this to ``creator OR explicit object-permission grant``
    intersected with corpus visibility — the manager shape mirrors
    :class:`opencontractserver.agents.models.AgentActionResultManager` so
    that widening is a localised change.
    """

    def visible_to_user(self, user, lightweight: bool = False):
        from opencontractserver.shared.services.authorization.discovery import (
            personal_reports,
        )

        return personal_reports(self, user)


class ResearchReportManager(BaseVisibilityManager):
    """Manager exposing ``visible_to_user`` via the queryset above."""

    def get_queryset(self) -> ResearchReportQuerySet:
        return ResearchReportQuerySet(self.model, using=self._db)

    def visible_to_user(
        self,
        user=None,
        lightweight: bool = False,
        with_doc_label_annotations: bool = False,
    ) -> ResearchReportQuerySet:
        return self.get_queryset().visible_to_user(user, lightweight=lightweight)

    def user_can(
        self,
        user,
        instance,
        permission,
        *,
        include_group_permissions: bool = True,
        request=None,
    ) -> bool:
        """The creator has every right to a report they can open. Nobody else has any."""
        actor = resolve_user_for_user_can(user)
        if actor is None:
            return False
        return self.visible_to_user(actor).filter(pk=instance.pk).exists()


class ResearchReport(BaseOCModel):
    """A long-running corpus-scoped research job and its final report.

    The lifecycle is driven by :class:`ResearchReportService` and the
    ``run_deep_research`` Celery task. Status transitions:

        QUEUED -> RUNNING -> COMPLETED | FAILED | CANCELLED

    ``content`` is the rendered Markdown report (footnote-style citations);
    the structured ``findings`` / ``citations`` / ``tool_call_log`` JSON
    sidecars hold the agent's working state and the verifiable provenance
    used to build the report.
    """

    # ------------------------------------------------------------------
    # Identity & scope
    # ------------------------------------------------------------------
    corpus = models.ForeignKey(
        "corpuses.Corpus",
        on_delete=models.CASCADE,
        related_name="research_reports",
    )
    # Optional widening of scope. The run still has an anchor ``corpus`` (the
    # agent, its vector store and its embedder are corpus-bound), but when a
    # group is set the retrieval closure fans across every corpus in it that
    # the *creator* can read — resolved at query time, so adding a corpus to
    # the group does not retroactively widen a finished report, and removing
    # access narrows the next run rather than leaking the last one.
    corpus_group = models.ForeignKey(
        "corpuses.CorpusGroup",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="research_reports",
        help_text=(
            "Search across this group's visible corpora instead of the anchor "
            "corpus alone."
        ),
    )
    title = models.CharField(max_length=255, default="Untitled Research Report")
    slug = models.SlugField(
        max_length=160,
        unique=True,
        blank=True,
        db_index=True,
    )
    prompt = models.TextField(help_text="The user's research task")

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    status = models.CharField(
        max_length=20,
        choices=[(status.value, status.name) for status in JobStatus],
        default=JobStatus.QUEUED.value,
        db_index=True,
    )
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    last_progress_at = models.DateTimeField(null=True, blank=True, db_index=True)
    error_message = models.TextField(blank=True)
    cancel_requested = models.BooleanField(default=False)

    # ------------------------------------------------------------------
    # Budget
    # ------------------------------------------------------------------
    max_steps = models.IntegerField(
        default=getattr(
            settings, "DEEP_RESEARCH_DEFAULT_MAX_STEPS", DEFAULT_MAX_STEPS_FALLBACK
        ),
    )
    step_count = models.IntegerField(default=0)

    # ------------------------------------------------------------------
    # Output
    # ------------------------------------------------------------------
    content = models.TextField(
        blank=True, help_text="Rendered final markdown report with footnote citations"
    )
    plan = models.TextField(
        blank=True,
        help_text=(
            "The agent's living high-level plan. Re-injected into the system "
            "prompt at the start of every run so the original task and "
            "strategy survive context compaction and worker restarts."
        ),
    )
    memory = models.JSONField(
        default=dict,
        blank=True,
        help_text=(
            "Durable key->entry memory store the agent writes to offload "
            "content beyond the context window. Each entry is "
            "{content, updated_at}. Survives compaction and worker restarts."
        ),
    )
    findings = models.JSONField(
        default=list, blank=True, help_text="Structured scratchpad of agent findings"
    )
    citations = models.JSONField(
        default=list,
        blank=True,
        help_text="Ordered footnote table: [{footnote, annotation_id, document_id, page, raw_text, similarity_score}]",
    )
    tool_call_log = models.JSONField(
        default=list,
        blank=True,
        help_text="Per-step tool invocation summary",
    )
    model_usage = models.JSONField(
        default=dict, blank=True, help_text="Token counts, model/provider, est. cost"
    )
    warnings = models.JSONField(
        default=list,
        blank=True,
        help_text="Non-fatal warnings (e.g. ['budget_exhausted'])",
    )

    # ------------------------------------------------------------------
    # Provenance links
    # ------------------------------------------------------------------
    source_annotations = models.ManyToManyField(
        "annotations.Annotation",
        blank=True,
        related_name="cited_in_research_reports",
        help_text="Annotations cited in the final report",
    )
    source_documents = models.ManyToManyField(
        "documents.Document",
        blank=True,
        related_name="cited_in_research_reports",
        help_text="Documents that the cited annotations belong to",
    )
    # What reading the report depends on: everything the run searched or cited,
    # in a finding or in the final text. ``personal_reports`` in
    # ``authorization/discovery.py`` holds the rule. Entries are only ever added,
    # because the findings and the agent's notes keep what they quote. They are
    # ids rather than relations so that they outlive their source.
    searched_corpus_ids = ArrayField(models.BigIntegerField(), default=list, blank=True)
    cited_document_ids = ArrayField(models.BigIntegerField(), default=list, blank=True)
    cited_analysis_ids = ArrayField(models.BigIntegerField(), default=list, blank=True)
    cited_extract_ids = ArrayField(models.BigIntegerField(), default=list, blank=True)
    sources_withdrawn = models.BooleanField(
        default=False,
        help_text="A source was deleted while the creator could not read it, so "
        "the report stays closed.",
    )
    SOURCE_RECORD_OF = {
        "corpuses.Corpus": "searched_corpus_ids",
        "documents.Document": "cited_document_ids",
        "analyzer.Analysis": "cited_analysis_ids",
        "extracts.Extract": "cited_extract_ids",
    }
    conversation = models.ForeignKey(
        "conversations.Conversation",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="research_reports",
        help_text="Chat conversation that kicked this off, if any",
    )
    originating_message = models.ForeignKey(
        "conversations.ChatMessage",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="triggered_research_reports",
        help_text="User chat message that triggered this run, if any",
    )
    workspace_document = models.ForeignKey(
        "documents.Document",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="research_report_saves",
        help_text=(
            "Markdown copy of this report filed in the creator's personal "
            "'My Documents' workspace. A convenience link, not the idempotency "
            "key — the save is keyed by path, so re-finalizing versions the "
            "same file in place. Null when the report has not completed, or "
            "when the (deliberately non-fatal) workspace write failed."
        ),
    )

    objects = ResearchReportManager()  # type: ignore[misc]

    class Meta:
        ordering = ["-created"]
        indexes = [
            models.Index(fields=["corpus", "status"]),
            models.Index(fields=["creator", "-created"]),
            models.Index(fields=["status", "last_progress_at"]),
            # Asked for every document that is deleted.
            GinIndex(fields=["cited_document_ids"], name="research_cited_documents"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(max_steps__gt=0),
                name="research_report_max_steps_positive",
            ),
        ]

    def __str__(self) -> str:
        return f"ResearchReport({self.title!r}, status={self.status}, corpus={self.corpus_id})"

    # ------------------------------------------------------------------
    # Slug auto-generation (mirrors AgentConfiguration.save)
    # ------------------------------------------------------------------
    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.title) or "research-report"
            slug = base[:140]
            counter = 1
            while ResearchReport.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug = f"{base[:140 - len(str(counter)) - 1]}-{counter}"
                counter += 1
            self.slug = slug
        super().save(*args, **kwargs)

    # ------------------------------------------------------------------
    # Derived properties
    # ------------------------------------------------------------------
    @property
    def duration_seconds(self) -> float | None:
        """Wall-clock run time, always derived from the timestamps — never stored.

        If this is ever converted to a stored field, any caller that sets
        ``started_at`` / ``completed_at`` directly (bypassing ``finalize()``)
        will need to set the stored field explicitly instead.
        """
        if self.started_at and self.completed_at:
            return (self.completed_at - self.started_at).total_seconds()
        return None

    # Not a column: set on the instance of the worker that wrote the report.
    finalized_here = False

    @property
    def is_terminal(self) -> bool:
        return self.status in (
            JobStatus.COMPLETED.value,
            JobStatus.FAILED.value,
            JobStatus.CANCELLED.value,
        )

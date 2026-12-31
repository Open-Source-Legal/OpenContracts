"""Management-command adapter for the reusable authority-pack service."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.core.management.base import BaseCommand, CommandError

from opencontractserver.enrichment.services.authority_pack_service import (
    AuthorityPackPlan,
    AuthorityPackService,
    _ValidatedCorpus,
)
from opencontractserver.enrichment.services.authority_permissions import (
    DENIED,
    is_authority_admin,
)

User = get_user_model()

# Kept importable for older tests and third-party commands which built validated
# declarations before invoking the loader.  The implementation lives in the
# service; this module contains no second copy of it.
__all__ = ["Command", "_ValidatedCorpus"]


class Command(AuthorityPackService, BaseCommand):
    # The service base is load-bearing, NOT vestigial: this command's own body
    # calls ``AuthorityPackService.<method>`` explicitly, but the loader tests
    # resolve ~30 of those validation helpers THROUGH ``Command`` (see
    # ``test_authority_pack_loader.py``, which imports it as
    # ``AuthorityPackLoaderCommand``). Dropping the base class to tidy the MRO
    # breaks every one of them. Reattach the tests to ``AuthorityPackService``
    # first if this is ever untangled.
    help = (
        "Load an authority pack (taxonomy + per-area content + personas) from a "
        "pack directory containing a pack.yaml manifest. Idempotent and re-runnable."
    )

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument(
            "--path", required=True, help="Pack directory (contains pack.yaml)."
        )
        parser.add_argument(
            "--creator", required=True, help="Username owning the seeded corpora."
        )
        parser.add_argument(
            "--public",
            action="store_true",
            help="Publish each corpus so its authorities resolve for all users.",
        )
        parser.add_argument(
            "--no-relink",
            action="store_true",
            help="Skip the reactive re-link of corpora citing the seeded keys.",
        )
        parser.add_argument(
            "--check",
            action="store_true",
            help=(
                "Validate the pack and print the install plan without writing "
                "anything. Use this to verify a sideloaded pack before install."
            ),
        )

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            creator = User.objects.get(username=options["creator"])
        except User.DoesNotExist as exc:
            raise CommandError(f"No user named {options['creator']!r}") from exc
        if not is_authority_admin(creator):
            raise CommandError(DENIED)

        if options["check"]:
            plan = AuthorityPackService.preflight_path(
                Path(options["path"]), creator=creator
            )
            if (options["public"] or plan.public_count) and not plan.can_publish:
                raise CommandError(
                    "This authority pack is not approved for public installation."
                )
            self._report_preflight(plan)
            return

        try:
            result = AuthorityPackService.install_path(
                Path(options["path"]),
                creator=creator,
                make_public=options["public"],
                relink=not options["no_relink"],
            )
        except PermissionDenied as exc:
            raise CommandError(str(exc)) from exc
        if result.taxonomy_summary is not None:
            namespaces = result.taxonomy_summary["namespaces"]
            equivalences = result.taxonomy_summary["equivalences"]
            self.stdout.write(
                self.style.SUCCESS(
                    "taxonomy loaded: "
                    f"namespaces created={namespaces['created']} "
                    f"updated={namespaces['updated']} "
                    "skipped_foreign_baseline="
                    f"{namespaces['skipped_foreign_baseline']} "
                    f"total={namespaces['total']}; "
                    f"equivalences created={equivalences['created']} "
                    f"updated={equivalences['updated']} "
                    f"total={equivalences['total']}"
                )
            )
            if namespaces["skipped_foreign_baseline"]:
                self.stdout.write(
                    self.style.WARNING(
                        f"{namespaces['skipped_foreign_baseline']} prefix(es) "
                        "already owned by another baseline origin were left "
                        "untouched (first writer wins) — see the log for the "
                        "colliding prefixes."
                    )
                )

        for summary in result.corpus_summaries:
            self.stdout.write(
                self.style.SUCCESS(
                    f"corpus {summary['corpus_id']} ({summary['title']}): "
                    f"{summary['documents_created']} created, "
                    f"{summary['documents_updated']} updated, "
                    f"{summary['documents_metadata_updated']} metadata-updated, "
                    f"{summary['documents_skipped']} skipped, "
                    f"{summary['documents_restamped']} restamped."
                )
            )
            if summary["refused_keys"]:
                self.stdout.write(
                    self.style.WARNING(
                        "Left as they are, because the creator may not replace the "
                        f"documents: {', '.join(summary['refused_keys'])}."
                    )
                )

        self.stdout.write(
            self.style.SUCCESS(
                "relationships loaded: "
                + ", ".join(
                    f"{key}={value}"
                    for key, value in result.relationship_summary.items()
                )
            )
        )
        if result.relink_summary is not None:
            relink = result.relink_summary
            self.stdout.write(
                self.style.SUCCESS(
                    f"Re-link: {relink['corpora_relinked']}/"
                    f"{relink['corpora_checked']} corpora upgraded, "
                    f"{relink['law_references_linked']} references linked, "
                    f"{relink['links_restamped']} links restamped, "
                    f"{relink['corpora_failed']} failures."
                )
            )
        # Post-commit failures no longer abort the install (the pack is already
        # written when they happen), so the operator only learns about them if
        # they are printed here.
        for warning in result.post_commit_warnings:
            self.stdout.write(self.style.WARNING(warning))
        self.stdout.write(
            f"Activation: {result.pack.activation_status}; "
            f"version: {result.pack.active_version}; "
            f"fingerprint: {result.pack.active_fingerprint}"
        )

    def _report_preflight(self, plan: AuthorityPackPlan) -> None:
        """Print the same validation the GUI preflight runs, and write nothing.

        The Authority Console exposes this to an authority admin with a browser
        session; a headless deployment installing a sideloaded pack has no such
        session, so the check has to be reachable from the command line too.
        """
        self.stdout.write(
            f"pack {plan.pack_id} (schema v{plan.schema_version}) — "
            f"{plan.display_name}"
        )
        self.stdout.write(f"  fingerprint:    {plan.fingerprint}")
        self.stdout.write(f"  jurisdiction:   {plan.jurisdiction or '(unset)'}")
        self.stdout.write(
            f"  source hosts:   {', '.join(plan.source_hosts) or '(none)'}"
        )
        self.stdout.write(f"  approval:       {plan.approval_status}")
        for corpus in plan.corpora:
            self.stdout.write(
                f"  corpus {corpus.slug}: {corpus.action} "
                f"({corpus.section_count} seed section(s), "
                f"approval {corpus.approval_status})"
            )
        if not plan.valid:
            raise CommandError(plan.validation_error or "Pack failed validation.")
        self.stdout.write(
            self.style.SUCCESS(
                f"pack is valid; {plan.total_corpora} corpus/corpora would converge. "
                "No changes were written."
            )
        )

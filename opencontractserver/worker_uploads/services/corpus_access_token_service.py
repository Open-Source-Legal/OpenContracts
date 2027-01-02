"""``CorpusAccessToken`` service — per-corpus token CRUD.

Tokens are scoped to a single corpus. Both the create and revoke flows are
**gated by ownership / superuser**: only the corpus creator (or a superuser)
may issue or revoke a token for a corpus, and neither may from behind an ethical
wall. The list flow uses the same gate.

Phase 5 of the service-layer centralization roadmap — see
``docs/refactor_plans/2026-05-19-service-layer-centralization-design.md``.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from django.db import transaction

from opencontractserver.shared.audit_actor import acting_with
from opencontractserver.shared.services.authorization.ethical_walls import walled_rows
from opencontractserver.shared.services.authorization.other_rules import also_decides
from opencontractserver.shared.services.base import BaseService
from opencontractserver.shared.services.conventions import ServiceResult
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.worker_uploads.services.worker_account_service import (
    WorkerAccountService,
)

if TYPE_CHECKING:
    from datetime import datetime

    from django.db.models import QuerySet

    from opencontractserver.worker_uploads.models import CorpusAccessToken

logger = logging.getLogger(__name__)


class CorpusAccessTokenService(BaseService):
    """Per-corpus access-token CRUD (superuser-or-creator gated)."""

    @classmethod
    def worker_may(cls, token: CorpusAccessToken, action: PermissionTypes) -> bool:
        """Whether a worker may use its ``CorpusAccessToken`` for ``action`` in the corpus.

        The token is all it needs. But a wall around the corpus stops the account of the
        worker like any other, and a legal hold stops everyone. Walls around the owner of the
        corpus do not count (``ethical_walls.py::_whose``).
        """
        from opencontractserver.corpuses.models import Corpus

        worker = token.worker_account.user
        closed = walled_rows(Corpus, worker, action).filter(pk=token.corpus_id).first()
        if closed is None:
            return True
        with acting_with(token):
            cls.refused(worker, closed, action)
        return False

    @classmethod
    def list_for_corpus(
        cls,
        user: Any,
        corpus_id: Any,
        *,
        is_active: bool | None = None,
    ) -> ServiceResult[QuerySet]:
        """Return the corpus's access tokens, annotated for the resolver.

        Superusers may list any corpus; non-superusers must be the corpus's
        creator. Returns ``ServiceResult.failure("Not found or permission
        denied.")`` for both not-found and not-permitted (IDOR rule). On
        success, the queryset is annotated with ``_pending`` / ``_completed`` /
        ``_failed`` upload counts.
        """
        from django.db.models import Count, Q

        from opencontractserver.corpuses.models import Corpus
        from opencontractserver.worker_uploads.models import CorpusAccessToken

        corpora = cls.owned_rows(Corpus.objects.all(), user, admins=True)
        corpus = cls.find(corpora, corpus_id, user)
        if corpus is None:
            return ServiceResult.failure("Not found or permission denied.")

        token_qs = (
            CorpusAccessToken.objects.filter(corpus=corpus)
            .select_related("worker_account")
            .order_by("-created")
        )
        if is_active is not None:
            token_qs = token_qs.filter(is_active=is_active)

        token_qs = token_qs.annotate(
            _pending=Count("uploads", filter=Q(uploads__status="PENDING")),
            _completed=Count("uploads", filter=Q(uploads__status="COMPLETED")),
            _failed=Count("uploads", filter=Q(uploads__status="FAILED")),
        )
        return ServiceResult.success(token_qs)

    @classmethod
    def create_token(
        cls,
        user: Any,
        *,
        worker_account_id: Any,
        corpus_id: Any,
        expires_at: datetime | None = None,
        rate_limit_per_minute: int = 0,
        can_push_authority_sections: bool = False,
    ) -> ServiceResult[tuple[CorpusAccessToken, str]]:
        """Issue a new corpus-scoped access token.

        Authorisation: the caller must be a superuser OR the corpus's
        creator. The corpus gate is IDOR-safe — nonexistent ``corpus_id``
        and an existing-but-not-owned ``corpus_id`` both surface the unified
        "Not found or permission denied." message (matching ``list_for_corpus``
        / ``revoke_token``). The "Worker account not found." failure message
        is preserved verbatim from the pre-relocation mutation.

        Returns a tuple ``(token, plaintext_key)`` on success. The plaintext
        is shown only once — the stored row only retains the SHA-256 hash.
        """
        from opencontractserver.corpuses.models import Corpus
        from opencontractserver.worker_uploads.models import CorpusAccessToken

        # Compose the owner-or-superuser gate into the queryset so a
        # nonexistent corpus_id and a corpus_id the caller doesn't own
        # collapse onto the same response. Matches ``list_for_corpus`` /
        # ``revoke_token`` IDOR-safe pattern.
        corpus = cls.own_row(
            Corpus.objects.all(),
            corpus_id,
            user,
            PermissionTypes.PERMISSION,
            admins=True,
        )
        if corpus is None:
            return ServiceResult.failure("Not found or permission denied.")

        accounts = WorkerAccountService.list_visible_accounts(user)
        account = accounts.filter(pk=worker_account_id).first()
        if account is None:
            return ServiceResult.failure("Worker account not found.")

        with transaction.atomic():  # With the entry in the audit trail (``signals.py``).
            token, plaintext_key = CorpusAccessToken.create_token(
                worker_account=account,
                corpus=corpus,
                expires_at=expires_at,
                rate_limit_per_minute=rate_limit_per_minute,
                can_push_authority_sections=can_push_authority_sections,
                issued_by=user,
            )
        cls.log_action("Created", token, user, corpus=corpus.id)
        return ServiceResult.success((token, plaintext_key))

    @classmethod
    def revoke_token(
        cls,
        user: Any,
        token_id: Any,
    ) -> ServiceResult[None]:
        """Revoke (deactivate) a corpus access token.

        Returns the unified IDOR-safe "Not found or permission denied." for
        both not-found and not-permitted; the lookup composes the
        owner-or-superuser gate into the queryset so the two branches are
        indistinguishable.
        """
        from opencontractserver.corpuses.models import Corpus
        from opencontractserver.worker_uploads.models import CorpusAccessToken

        # A legal hold does not stop this: it takes a right away, and the hold does not
        # stop the uploads that the token lets in.
        corpora = cls.owned_rows(Corpus.objects.all(), user, admins=True)
        tokens = CorpusAccessToken.objects.filter(corpus__in=corpora)
        token = cls.one_of(tokens, token_id, user, PermissionTypes.UPDATE)
        if token is None:
            return ServiceResult.failure("Not found or permission denied.")

        with transaction.atomic():
            # Two who revoke it at once leave one entry in the audit trail
            # (``signals.py``), because the second waits and finds it revoked.
            token.refresh_from_db(
                from_queryset=CorpusAccessToken.objects.select_for_update()
            )
            token.is_active = False
            token.save(update_fields=["is_active"])
        cls.log_action("Revoked", token, user)
        return ServiceResult.success(None)


also_decides(
    "corpuses.Corpus",
    "issue upload tokens for it",
    "worker_uploads/services/corpus_access_token_service.py::create_token",
    lambda user, corpus: BaseService.owns(
        user, corpus, PermissionTypes.PERMISSION, admins=True
    ),
)

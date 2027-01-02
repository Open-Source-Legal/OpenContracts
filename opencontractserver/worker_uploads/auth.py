"""
DRF authentication backend for CorpusAccessToken-based worker auth.

Workers authenticate via:
    Authorization: WorkerKey <token>

The backend hashes the incoming plaintext token with SHA-256 and looks up
the hash in the database. Only hashes are stored — plaintext tokens are
shown once at creation and never persisted.
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Optional

from rest_framework import authentication, exceptions, permissions
from rest_framework.views import APIView

from opencontractserver.shared.audit_actor import acting_with
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.worker_uploads.models import CorpusAccessToken, hash_token
from opencontractserver.worker_uploads.services.corpus_access_token_service import (
    CorpusAccessTokenService,
)

logger = logging.getLogger(__name__)

WORKER_AUTH_PREFIX = "WorkerKey"
WORKER_REFUSED = "This worker may not do this in the corpus of its token."


class WorkerTokenAuthentication(authentication.BaseAuthentication):
    """
    Authenticates requests from external document-processing workers.

    Returns (user, token) where:
    - user: the auto-created Django User linked to the WorkerAccount
    - token: the CorpusAccessToken instance (available as request.auth)

    Every endpoint for workers comes by here, so this also asks ``worker_may``. What is
    staged is asked again when it is processed (``require_live_token``).
    """

    def authenticate(self, request: Any) -> Optional[tuple[Any, CorpusAccessToken]]:
        auth_header = authentication.get_authorization_header(request).decode("utf-8")
        if not auth_header:
            return None

        parts = auth_header.split()
        # Empty after split — only reachable for whitespace-only headers like "  "
        if len(parts) == 0 or parts[0] != WORKER_AUTH_PREFIX:
            return None

        if len(parts) == 1:
            raise exceptions.AuthenticationFailed(
                "Invalid WorkerKey header. No token provided."
            )
        if len(parts) > 2:
            raise exceptions.AuthenticationFailed(
                "Invalid WorkerKey header. Token must not contain spaces."
            )

        user, token = self._authenticate_token(parts[1])
        reads = request.method in permissions.SAFE_METHODS
        if not CorpusAccessTokenService.worker_may(
            token, PermissionTypes.READ if reads else PermissionTypes.UPDATE
        ):
            raise exceptions.PermissionDenied(WORKER_REFUSED)
        return user, token

    def _authenticate_token(self, plaintext_key: str) -> tuple[Any, CorpusAccessToken]:
        key_hash = hash_token(plaintext_key)
        key_prefix = plaintext_key[:8]
        try:
            token = CorpusAccessToken.objects.select_related(
                "worker_account", "worker_account__user", "issued_by", "corpus"
            ).get(key=key_hash)
        except CorpusAccessToken.DoesNotExist:
            logger.warning(
                "WorkerToken auth failed: invalid token (prefix=%s)", key_prefix
            )
            raise exceptions.AuthenticationFailed("Invalid worker token.")

        refusal = token.why_invalid()
        if refusal:
            logger.warning(
                "WorkerToken auth failed: %s account=%s (prefix=%s)",
                refusal,
                token.worker_account.name,
                key_prefix,
            )
            raise exceptions.AuthenticationFailed(refusal)

        return (token.worker_account.user, token)

    def authenticate_header(self, request: Any) -> str:
        return f'{WORKER_AUTH_PREFIX} realm="api"'


class TokenRefused(ValueError):
    """Why staged work of a worker cannot go on."""


def require_live_token(
    token: CorpusAccessToken | None,
    corpus_id: int,
    *,
    authority_sections: bool = False,
) -> CorpusAccessToken:
    """Return a live token for the staged corpus and requested capability.

    Callers load the token, worker account and linked user afresh. This check
    performs no writes and promises no cancellation after execution begins.
    What a worker uploads belongs to the creator of the corpus, so there has to be one.
    """
    if token is None:
        raise TokenRefused(
            "Corpus access token was deleted before this batch drained; "
            "re-push under a live token."
        )
    if not token.is_valid:
        raise TokenRefused(
            "Corpus access token was revoked or expired before this "
            "batch drained; re-push under a live token."
        )
    if token.corpus_id != corpus_id:
        raise TokenRefused(
            "Corpus access token no longer grants access to the staged corpus."
        )
    if authority_sections and not token.can_push_authority_sections:
        raise TokenRefused(
            "Corpus access token no longer carries the "
            "authority-section push capability; re-push under a token "
            "minted with --allow-authority-sections."
        )
    owner = token.corpus.creator
    if owner is None or not owner.is_active:
        raise TokenRefused(
            f"Corpus {corpus_id} has no creator, or an inactive one; "
            "cannot process this upload."
        )
    if not CorpusAccessTokenService.worker_may(token, PermissionTypes.UPDATE):
        raise TokenRefused(WORKER_REFUSED)
    return token


@contextmanager
def resuming(token_id: Any, corpus_id: Any) -> Iterator[None]:
    """Around a job that goes on with an import, which may be one of a worker.

    ``token_id`` is ``None`` for the import of a person. ``TokenRefused`` if the token is no
    longer good for the corpus (``require_live_token``).
    """
    if token_id is None:
        yield
        return
    tokens = CorpusAccessToken.objects.select_related(
        "worker_account__user", "issued_by", "corpus__creator"
    )
    token = require_live_token(tokens.filter(pk=token_id).first(), corpus_id)
    with acting_with(token):
        yield


class IsValidWorkerToken(permissions.BasePermission):
    """
    Ensure the request was authenticated with a valid CorpusAccessToken.

    WorkerTokenAuthentication already validates is_active, account status,
    and expiry before returning successfully. This permission class only
    needs to confirm that the auth backend actually ran (i.e. request.auth
    is a CorpusAccessToken, not a session or JWT token that happened to pass
    through a different backend).
    """

    def has_permission(self, request: Any, view: Any) -> bool:
        return isinstance(request.auth, CorpusAccessToken)


class WorkerView(APIView):
    """For the endpoints that only a ``CorpusAccessToken`` opens."""

    authentication_classes = [WorkerTokenAuthentication]
    permission_classes = [IsValidWorkerToken]

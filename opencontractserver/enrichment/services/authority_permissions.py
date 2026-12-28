"""The single authority-admin permission gate.

The authority-management surface (namespaces, the discovery frontier, runtime
key-equivalences) is system-wide global data with **no per-object permissions**,
so it cannot use the corpus/document object-permission model. Before this module each
surface re-derived its own superuser check inline, so widening the role later
would mean hunting down every copy.

``is_authority_admin`` is the ONE definition every authority service, node, and
mutation funnels through. Today it is "an authenticated superuser"; the single
future seam to widen it (a dedicated group / a ``law_librarian`` flag that may
curate namespaces + mappings without full superuser) lives here and nowhere
else. The companion ``DENIED`` string is the opaque denial every authority
surface returns — identical whether the row is missing or the caller lacks
access, so the superuser-only surface is no existence oracle.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from opencontractserver.shared.services.authorization import log_denial
from opencontractserver.shared.services.authorization.roles import site_admin
from opencontractserver.types.enums import PermissionTypes

if TYPE_CHECKING:
    from opencontractserver.shared.services.authorization.corpus_actions import (
        RunScope,
    )

# Opaque denial — identical for "not found" and "not permitted" so the
# authority surface (no per-object perms) leaks no existence signal.
DENIED = "Resource not found or you do not have permission."

LLM_TIER_DENIED = "Only authority administrators can enable the LLM tier."


def is_authority_admin(user: Any) -> bool:
    """Return ``True`` iff ``user`` may administer global authority data.

    The single gate for the whole authority-management surface. Authenticated
    superuser today; widen HERE (and only here) to introduce a finer-grained
    law-librarian role later.
    """
    return bool(user and getattr(user, "is_authenticated", False) and site_admin(user))


def administers_authorities(
    user: Any, subject: Any, action: PermissionTypes, *, pk: Any = None
) -> bool:
    """``is_authority_admin`` before a write. The other arguments are for ``log_denial``."""
    allowed = is_authority_admin(user)
    if not allowed:
        log_denial(user, subject, action, pk=pk)
    return allowed


def may_use_llm_tier(
    user: Any, requested: Any, run_scope: RunScope | None = None
) -> bool:
    """Whether a detection run may include the LLM tier, if it asks for it.

    The tier spends the installation's tokens and sends document text to an
    external provider, so it takes an authority administrator on every surface.
    An unattended agent (``run_scope``) acts as whoever triggered it but follows
    what the installer of its action wrote, so both have to be one.
    """
    if not requested:
        return True
    return is_authority_admin(user) and (
        run_scope is None or is_authority_admin(run_scope.installer)
    )

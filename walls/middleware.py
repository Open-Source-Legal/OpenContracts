"""Optional middleware."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from walls import audit


class AuditActorMiddleware:
    """Attribute access-control changes made during a request to its user.

    Place it after ``AuthenticationMiddleware``.
    """

    def __init__(self, get_response: Callable[[Any], Any]) -> None:
        self.get_response = get_response

    def __call__(self, request: Any) -> Any:
        token = audit.set_actor(getattr(request, "user", None))
        try:
            return self.get_response(request)
        finally:
            audit.reset_actor(token)

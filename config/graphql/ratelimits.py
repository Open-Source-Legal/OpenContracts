"""
GraphQL rate limiting — backward-compatible re-export layer.

All core logic lives in :mod:`config.ratelimit`.  This module re-exports
the public API so that existing imports across 21+ mutation/query files
continue to work without modification.
"""

from typing import Any

from strawberry.extensions import FieldExtension

from config.ratelimit.decorators import (  # noqa: F401
    RateLimitExceeded,
    graphql_ratelimit,
    graphql_ratelimit_dynamic,
)
from config.ratelimit.keys import get_client_ip_from_http as get_client_ip  # noqa: F401
from config.ratelimit.rates import RateLimits, get_user_tier_rate  # noqa: F401


class RateLimited(FieldExtension):
    """A limit on a field, by the tier of the user. Each field has a count of its own.

    ``category`` is an attribute of ``RateLimits``, such as ``"WRITE_LIGHT"``.
    """

    def __init__(self, category: str) -> None:
        self.get_rate = get_user_tier_rate(category)

    def resolve(self, next_: Any, source: Any, info: Any, **kwargs: Any) -> Any:
        @graphql_ratelimit_dynamic(get_rate=self.get_rate, group=info.field_name)
        def call(source: Any, info: Any) -> Any:
            return next_(source, info, **kwargs)

        return call(source, info)

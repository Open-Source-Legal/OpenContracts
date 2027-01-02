"""Which entries of the audit trail say something new.

A page asks again and again for the same rows, and an entry for each time would say no
more than the first. The cache knows what was stored lately.
"""

import logging
from collections.abc import Iterable
from typing import Any

from django.core.cache import cache
from django.db.models import Model

logger = logging.getLogger(__name__)


def news_key(
    event: str, user_id: Any, model: type[Model], pk: Any, via: str, token: Any
) -> str:
    """One for each kind of way in: an agent may ask for what its person has asked for as
    well. ``token`` tells apart a person and their API keys, and the workers that share
    an account."""
    kind = via.partition(" ")[0]
    key = f"{event}:{user_id}:{model._meta.label_lower}:{pk}:{kind}"
    return key if token is None else f"{key}:{token.pk}"


def is_news(key: str, seconds: int) -> bool:
    """Not within ``seconds`` of the last time. Asking counts as that time."""
    try:
        added = cache.add(key, True, seconds)
    except Exception:
        added = None
    # ``None`` if there is no cache (``DJANGO_REDIS_IGNORE_EXCEPTIONS``). Too many
    # entries are better than none.
    return added is not False


def forget_news(keys: Iterable[str]) -> None:
    """For what was not stored after all."""
    try:
        cache.delete_many(list(keys))
    except Exception:
        logger.warning("Could not forget audit entries that were not stored")

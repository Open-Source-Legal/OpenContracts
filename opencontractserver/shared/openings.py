"""The audit trail of what people open, for ``AUDIT_OPENS``.

An entry ``opened`` says who opened which document or corpus, when, and which way they came
(``via``, see ``audit_actor.coming_by``). Opening means to ask for it by its ID or address
and to get it, or to get the link to a file of the document. So each lookup ends in one of
two entries: this one, or the refused read of ``refusals.py``.

``refusals.Refusals`` keeps an ``Openings`` for each request, message and task, and stores it
when the answer is out. Until then it costs no query.
"""

from __future__ import annotations

import logging
from typing import Any, NamedTuple

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Model
from walls.ctypes import get_content_type
from walls.models import AuditEvent

from opencontractserver.constants.permissioning import (
    AUDIT_INSERT_BATCH_SIZE,
    OPENED,
    OPENED_MODELS,
    OPENED_ONCE_IN_SECONDS,
)
from opencontractserver.shared.audit_news import forget_news, is_news, news_key

logger = logging.getLogger(__name__)


class Opening(NamedTuple):
    user_id: Any
    model: type[Model]
    pk: Any
    via: str
    token: Any  # Of a worker, as in ``Refusals.tokens``.

    @property
    def key(self) -> str:
        return news_key(OPENED, *self)


def is_recorded(model: type[Model]) -> bool:
    return model._meta.label_lower in OPENED_MODELS


class Openings:
    """Those of one request, message or task."""

    def __init__(self) -> None:
        self.by_key: dict[str, Opening] = {}

    def __bool__(self) -> bool:
        return bool(self.by_key)

    def add(self, opening: Opening) -> None:
        """The first one counts, if it is opened several times."""
        self.by_key.setdefault(opening.key, opening)

    def store(self) -> None:
        """Whoever opened something has it by now, whether or not this works."""
        new = [
            opening
            for key, opening in self.by_key.items()
            if is_news(key, OPENED_ONCE_IN_SECONDS)
        ]
        if not new:
            return
        try:
            with transaction.atomic():
                self._write(new)
        except Exception:
            logger.exception("Could not store that %s rows were opened", len(new))
            forget_news(opening.key for opening in new)

    @staticmethod
    def _write(openings: list[Opening]) -> None:
        people = get_user_model().objects.in_bulk({each.user_id for each in openings})
        AuditEvent.objects.bulk_create(
            (
                AuditEvent(
                    action=OPENED,
                    actor=people.get(each.user_id),
                    actor_repr=str(people.get(each.user_id) or each.user_id)[:255],
                    content_type=get_content_type(each.model),
                    object_pk=str(each.pk),
                    permission=f"read_{each.model._meta.model_name}",
                    detail={
                        **({"via": each.via} if each.via else {}),
                        **(each.token.audit_detail() if each.token else {}),
                    },
                )
                for each in openings
            ),
            batch_size=AUDIT_INSERT_BATCH_SIZE,
        )

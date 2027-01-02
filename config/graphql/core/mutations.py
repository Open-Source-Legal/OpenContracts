"""DRF-serializer-backed mutation implementations.

Faithful ports of ``config.graphql.base.DRFMutation.mutate`` and
``config.graphql.base.DRFDeletion.mutate`` operating on strawberry payload
classes. Generated mutation resolvers call these with the values that were
previously declared on the graphene ``IOSettings`` inner class.
"""

from __future__ import annotations

import logging
import traceback
from collections.abc import Callable, Sequence
from typing import Any

from rest_framework import serializers
from strawberry.extensions import FieldExtension

from config.graphql.core.auth import require_authenticated
from config.ratelimit.decorators import graphql_ratelimit
from config.ratelimit.rates import RateLimits
from opencontractserver.shared import refusals
from opencontractserver.shared.audit_actor import coming_by
from opencontractserver.shared.request_memo import forget_memos
from opencontractserver.shared.services.conventions import ServiceResult
from opencontractserver.shared.services.records import RecordService
from opencontractserver.utils.ids import from_global_id, to_global_id

logger = logging.getLogger(__name__)


class NameTheField(FieldExtension):
    """On each query, so that the audit trail says which one was refused something."""

    def resolve(self, next_: Any, source: Any, info: Any, **kwargs: Any) -> Any:
        with coming_by("graphql", info.field_name):
            return next_(source, info, **kwargs)


class ForgetAccess(FieldExtension):
    """After a mutation, its payload and the next mutation look everything up again.

    If it was refused, the audit trail gets what it did not find because the person cannot
    read it.
    """

    def resolve(self, next_: Any, source: Any, info: Any, **kwargs: Any) -> Any:
        try:
            with coming_by("graphql", info.field_name), refusals.writing() as write:
                result = next_(source, info, **kwargs)
                write.is_refused = getattr(result, "ok", True) is False
            return result
        finally:
            forget_memos()


def format_validation_error(ve: serializers.ValidationError) -> str:
    """Port of ``DRFMutation.format_validation_error``."""
    if isinstance(ve.detail, dict):
        errors = "; ".join(
            f"{field}: "
            + (errs if isinstance(errs, str) else ", ".join(str(e) for e in errs))
            for field, errs in ve.detail.items()
        )
    elif isinstance(ve.detail, list):
        errors = "; ".join(str(e) for e in ve.detail)
    else:
        errors = str(ve.detail)
    return f"Mutation failed due to error: {errors}"


def drf_mutation(
    *,
    payload_cls: type,
    model: type,
    serializer: type,
    type_name: str,
    pk_fields: Sequence[str] = (),
    lookup_field: str = "id",
    root: Any = None,
    info: Any = None,
    kwargs: dict[str, Any],
) -> Any:
    """Port of ``DRFMutation.mutate`` (create/update via DRF serializer)."""
    require_authenticated(info)
    # ``group="mutate"`` keeps DRF-routed mutations in the SAME fixed-window
    # rate bucket as every hand-ported ``mutate`` resolver. Without it the
    # decorator derives the group from ``func.__name__`` — here a ``lambda``,
    # i.e. ``"<lambda>"`` — splitting these off into a separate counter and
    # roughly doubling a user's combined write budget. Matches the graphene
    # baseline, where all mutations shared the one ``"mutate"`` group.
    _ratelimited = graphql_ratelimit(rate=RateLimits.WRITE_MEDIUM, group="mutate")(
        lambda _root, _info, **kw: _drf_mutation_body(
            payload_cls=payload_cls,
            model=model,
            serializer=serializer,
            type_name=type_name,
            pk_fields=pk_fields,
            lookup_field=lookup_field,
            info=_info,
            kwargs=kw,
        )
    )
    return _ratelimited(root, info, **kwargs)


def _drf_mutation_body(
    *,
    payload_cls: type,
    model: type,
    serializer: type,
    type_name: str,
    pk_fields: Sequence[str],
    lookup_field: str,
    info: Any,
    kwargs: dict[str, Any],
    update: Callable[..., ServiceResult] | None = None,
) -> Any:
    """``update(user, pk, serializer, data)`` takes the place of ``RecordService.update``
    for a model with rules of its own about that."""
    ok = False
    obj_id = None
    obj: Any

    try:
        if not info.context.user:
            raise ValueError("No user in this request...")

        for pk_field in pk_fields:
            if kwargs.get(pk_field) is None:
                continue
            raw_value = kwargs[pk_field]
            if isinstance(raw_value, list):
                kwargs[pk_field] = [from_global_id(each)[1] for each in raw_value]
            else:
                kwargs[pk_field] = from_global_id(raw_value)[1]

        if lookup_field in kwargs and update is not None:
            result = update(
                info.context.user,
                from_global_id(kwargs[lookup_field])[1],
                serializer,
                kwargs,
            )
            if not result.ok:
                return payload_cls(ok=False, message=result.error, obj_id=None)
            obj = result.value
        elif lookup_field in kwargs:
            obj = RecordService.update(
                info.context.user,
                model,
                from_global_id(kwargs[lookup_field])[1],
                serializer,
                kwargs,
            )
        else:
            obj = RecordService.create(info.context.user, serializer, kwargs)
        ok = True
        message = "Success"
        obj_id = to_global_id(type_name, obj.id)

    except serializers.ValidationError as ve:
        logger.warning(f"Validation error in mutation: {ve.detail}")
        message = format_validation_error(ve)

    except Exception:
        logger.error(traceback.format_exc())
        message = "Mutation failed due to an internal error."

    return payload_cls(ok=ok, message=message, obj_id=obj_id)


def drf_deletion(
    *,
    payload_cls: type,
    model: type,
    lookup_field: str = "id",
    delete: Callable[[Any, Any], None] | None = None,
    root: Any = None,
    info: Any = None,
    kwargs: dict[str, Any],
) -> Any:
    """Port of ``DRFDeletion.mutate`` — errors intentionally propagate raw.

    Refused if something that has to stay would go too. ``delete(user, obj)`` takes
    the place of ``obj.delete()`` for a model with rules of its own about that. It
    raises if it refuses.
    """
    require_authenticated(info)
    # See ``drf_mutation``: pin the shared ``"mutate"`` rate bucket rather than
    # inheriting the lambda's ``"<lambda>"`` group.
    _ratelimited = graphql_ratelimit(rate=RateLimits.WRITE_LIGHT, group="mutate")(
        lambda _root, _info, **kw: _drf_deletion_body(
            payload_cls=payload_cls,
            model=model,
            lookup_field=lookup_field,
            delete=delete,
            info=_info,
            kwargs=kw,
        )
    )
    return _ratelimited(root, info, **kwargs)


def _drf_deletion_body(
    *,
    payload_cls: type,
    model: type,
    lookup_field: str,
    delete: Callable[[Any, Any], None] | None,
    info: Any,
    kwargs: dict[str, Any],
) -> Any:
    lookup_value = kwargs.get(lookup_field)
    if lookup_value is None:
        raise ValueError(
            f"'{lookup_field}' is required to identify the object to delete."
        )
    RecordService.delete(
        info.context.user, model, from_global_id(lookup_value)[1], delete=delete
    )
    return payload_cls(ok=True, message="Success!")

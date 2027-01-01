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
from typing import Any, cast

from django.db import transaction
from django.db.models import Model
from rest_framework import serializers
from strawberry.extensions import FieldExtension

from config.graphql.core.auth import require_authenticated
from config.ratelimit.decorators import graphql_ratelimit
from config.ratelimit.rates import RateLimits
from opencontractserver.constants.permissioning import REFERENCE_NOT_FOUND
from opencontractserver.shared import refusals
from opencontractserver.shared.audit_actor import coming_by
from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.shared.request_memo import forget_memos
from opencontractserver.shared.services.authorization.standard import (
    is_locked_by_other,
)
from opencontractserver.shared.services.base import BaseService
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.ids import from_global_id, to_global_id
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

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
) -> Any:
    ok = False
    obj_id = None

    try:
        if not info.context.user:
            raise ValueError("No user in this request...")

        # Ownership grants management permissions. Editing a shared object
        # must never turn an UPDATE grantee into its owner.
        is_update = lookup_field in kwargs
        if is_update:
            kwargs.pop("creator", None)
            kwargs.pop("creator_id", None)
        else:
            kwargs["creator"] = info.context.user.id

        for pk_field in pk_fields:
            if pk_field in kwargs:
                raw_value = kwargs[pk_field]
                if raw_value is None:
                    continue
                if isinstance(raw_value, list):
                    kwargs[pk_field] = [
                        from_global_id(global_id)[1] for global_id in raw_value
                    ]
                else:
                    kwargs[pk_field] = from_global_id(raw_value)[1]

                # A writable parent is not authority to attach someone else's
                # private label set (and expose its intrinsic fields). Labels
                # depend on the corpus: ``AnnotationSerializer`` checks them.
                # Categories are install-wide vocabulary, not private data.
                if pk_field == "label_set":
                    related_model = (
                        cast(type[Model], model)._meta.get_field(pk_field).related_model
                    )
                    if (
                        BaseService.get_or_none(
                            related_model,
                            kwargs[pk_field],
                            info.context.user,
                        )
                        is None
                    ):
                        raise serializers.ValidationError(
                            {pk_field: REFERENCE_NOT_FOUND}
                        )

        if is_update:
            lookup_pk = from_global_id(kwargs[lookup_field])[1]
            obj = BaseService.get_or_none(
                model, lookup_pk, info.context.user, wanted_for=PermissionTypes.UPDATE
            )
            if obj is None:
                raise model.DoesNotExist(  # type: ignore[attr-defined]
                    f"{model.__name__} matching query does not exist."
                )

            with transaction.atomic():
                _update_current(_current(obj), serializer, kwargs, request=info.context)
            ok = True
            message = "Success"
            obj_id = to_global_id(type_name, obj.id)

        else:
            obj_serializer = serializer(data=kwargs)
            obj_serializer.is_valid(raise_exception=True)
            obj = obj_serializer.save()

            set_permissions_for_obj_to_user(
                info.context.user,
                obj,
                [PermissionTypes.CRUD],
                is_new=True,
            )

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


def _current(obj: Any) -> Any:
    """``obj`` as it is now, locked until the change is saved.

    Saving writes the whole row. What somebody else has changed since it was read must
    not change back with it.
    """
    rows = without_tree_walk(type(obj)._base_manager.select_for_update())
    return rows.get(pk=obj.pk)


def _update_current(obj: Any, serializer: type, data: dict, *, request: Any) -> None:
    """Change a row that ``_current`` has locked, if the user may."""
    if is_locked_by_other(request.user, obj):
        raise PermissionError(
            "Specified object is locked by another user. Cannot be updated / edited."
        )

    if hasattr(obj, "backend_lock") and obj.backend_lock:
        raise serializers.ValidationError(
            "This object has been locked by the backend for processing. "
            "You cannot edit it at the moment."
        )

    permission_error = BaseService.require_permission(
        obj,
        request.user,
        PermissionTypes.UPDATE,
        error_message="You do not have permission to modify this object",
    )
    if permission_error:
        raise PermissionError(permission_error)

    obj_serializer = serializer(
        obj, data=data, partial=True, context={"request": request}
    )
    obj_serializer.is_valid(raise_exception=True)
    obj_serializer.save()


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
    pk = from_global_id(lookup_value)[1]
    obj = BaseService.get_or_none(
        model, pk, info.context.user, wanted_for=PermissionTypes.DELETE
    )
    if obj is None:
        raise model.DoesNotExist(  # type: ignore[attr-defined]
            f"{model.__name__} matching query does not exist."
        )

    if is_locked_by_other(info.context.user, obj):
        raise PermissionError(
            "Specified object is locked by another user. Cannot be deleted."
        )

    permission_error = BaseService.require_permission(
        obj,
        info.context.user,
        PermissionTypes.DELETE,
        error_message=(
            "You do not have sufficient permissions to delete requested object"
        ),
    )
    if permission_error:
        raise PermissionError(permission_error)

    if delete is None:
        kept = BaseService.require_deletable(obj, info.context.user)
        if kept:
            raise PermissionError(kept)
        obj.delete()
    else:
        delete(info.context.user, obj)
    return payload_cls(ok=True, message="Success!")

"""``BaseService`` — shared machinery for the OpenContracts service layer.

Every concrete service (``opencontractserver/*/services/*.py``) inherits
``BaseService``. It centralises the cross-cutting behaviour so per-model
services stay small and contain only model-specific fetch/mutate logic:

- IDOR-safe single-object lookup (``get_or_none``; ``is_readable`` when only the
  answer matters)
- permission-filtered queryset access (``filter_visible`` for new querysets
  from a model manager; ``filter_visible_qs`` for chaining onto an
  existing queryset or related manager in a single SQL pass)
- the search scope (``filter_retrievable`` for rows a search may return and
  ``retrieval_documents`` for the documents they come from)
- a uniform permission gate for write operations (``require_permission``)
- a boolean companion for UI-state flags (``user_has``)
- structured action logging (``log_action``)

Services are classmethod/staticmethod based — there is no per-call service
instance. Subclasses call ``cls.get_or_none(...)`` etc. directly.

Part of the Phase 1 service-layer foundation — see
docs/refactor_plans/2026-05-19-service-layer-centralization-design.md.
"""

from __future__ import annotations

import logging
from typing import Any

from opencontractserver.shared.services.authorization import (
    may,
    not_found,
    one_of,
    opened,
    refused,
    went_without,
)
from opencontractserver.shared.services.authorization.checked import (
    checked,
    is_checked,
    readable_by,
)
from opencontractserver.shared.services.authorization.deletion import reaching_a_hold
from opencontractserver.shared.services.authorization.ethical_walls import unwalled
from opencontractserver.shared.services.authorization.lookups import (
    find,
    is_readable,
    lookup,
    lookup_all,
)
from opencontractserver.shared.services.authorization.policies import (
    allowed,
    published,
    rights,
    rights_by_name,
)
from opencontractserver.shared.services.authorization.retrieval import (
    retrievable,
    source_documents,
)
from opencontractserver.shared.services.authorization.roles import (
    administers,
    own_row,
    owned_rows,
    owns,
)
from opencontractserver.shared.services.authorization.standard import (
    by_own_rights,
    has_own_rights,
    is_locked_by_other,
    shared_beyond,
    shared_with,
)
from opencontractserver.types.enums import PermissionTypes

logger = logging.getLogger(__name__)


class BaseService:
    """Base class for all service-layer services.

    The questions below without a text of their own are explained where they are answered.
    """

    # Before a write that takes a role, or to have made the row (``authorization/roles.py``).
    administers = staticmethod(administers)
    owns = staticmethod(owns)
    own_row = staticmethod(own_row)
    owned_rows = staticmethod(owned_rows)

    # What the audit trail has to know from a service that decides with a query of its own
    # (``authorization/__init__.py``). The lookups and gates here say it by themselves.
    one_of = staticmethod(one_of)
    refused = staticmethod(refused)
    not_found = staticmethod(not_found)
    went_without = staticmethod(went_without)
    opened = staticmethod(opened)

    # Rows that a service has chosen for somebody (``authorization/checked.py``).
    checked = staticmethod(checked)
    is_checked = staticmethod(is_checked)
    readable_by = staticmethod(readable_by)

    # What a row itself gives somebody: as author, by a grant or by the public flag. For a
    # rule that is stricter than that of the model. A list or a check of its own takes
    # ``filter_visible`` and ``user_has`` (``authorization/standard.py``).
    by_own_rights = staticmethod(by_own_rights)
    has_own_rights = staticmethod(has_own_rights)

    # What the API calls the ``rights`` to a row (``authorization/policies.py``).
    rights_by_name = staticmethod(rights_by_name)

    # About a row, whoever asks (``authorization/standard.py``, ``policies.py``).
    is_locked_by_other = staticmethod(is_locked_by_other)
    shared_beyond = staticmethod(shared_beyond)
    shared_with = staticmethod(shared_with)
    published = staticmethod(published)
    unwalled = staticmethod(unwalled)

    @staticmethod
    def get_or_none(
        model: Any,
        pk: Any,
        user: Any,
        permission: Any = None,
        *,
        attempt: bool = True,
        wanted_for: Any = None,
    ) -> Any | None:
        """The row, if it exists and ``user`` has ``permission`` (READ) on it.

        ``None`` otherwise, for a malformed ``pk`` too: a caller cannot tell a row
        that is missing from one that is forbidden, and must not try to. The audit trail
        gets the forbidden one, unless ``attempt=False`` says that nobody asked for it.

        A mutation that looks up a document by READ, and checks its change afterwards,
        names the change with ``wanted_for``. The audit trail needs it
        (``authorization/lookups.py::lookup``).
        """
        return lookup(
            model.objects, pk, user, permission, attempt=attempt, wanted_for=wanted_for
        )

    @staticmethod
    def get_all_or_none(model: Any, pks: Any, user: Any, permission: Any) -> Any | None:
        """A queryset of the rows with ``pks``, or ``None`` if one of them is missing
        or does not allow ``permission``. For batches that must not stop half-way."""
        return lookup_all(model.objects, pks, user, permission)

    @staticmethod
    def is_readable(model: Any, pk: Any, user: Any, *, attempt: bool = True) -> bool:
        """Whether ``get_or_none`` finds the row, in one query and without it."""
        return is_readable(model.objects, pk, user, attempt=attempt)

    @staticmethod
    def find(rows: Any, pk: Any, user: Any) -> Any | None:
        """``get_or_none`` among ``rows``, the ones that ``user`` can read where they ask:
        the documents of a corpus, or a queryset that loads more along with the row."""
        return find(rows, pk, user)

    @staticmethod
    def filter_visible(model: Any, user: Any, **kwargs: Any) -> Any:
        """The rows of ``model`` that ``user`` may read.

        ``kwargs`` go to the manager's ``visible_to_user``. They choose what to load
        along with documents (``shared/Managers.py::DocumentManager``).
        """
        return model.objects.visible_to_user(user, **kwargs)

    @staticmethod
    def filter_visible_qs(queryset: Any, user: Any, **kwargs: Any) -> Any:
        """The rows of ``queryset``, or of a related manager, that ``user`` may read.

        The filter is added to the query, so nothing looks up all visible rows of
        the model first. Something other than a queryset of a model with an access
        rule is a mistake in the caller and raises ``TypeError``: returning it as it
        is would show rows that nobody checked. Models whose manager offers
        ``visible_to_user`` but whose querysets do not (``BaseVisibilityManager``)
        go through ``filter_visible(Model, user).filter(pk__in=...)``.
        """
        rows = queryset.all() if callable(getattr(queryset, "all", None)) else queryset
        if not hasattr(rows, "visible_to_user"):
            raise TypeError(
                "filter_visible_qs received an object without a "
                f"`visible_to_user` method: {type(queryset).__name__}"
            )
        return rows.visible_to_user(user, **kwargs)

    @staticmethod
    def allowed(rows: Any, user: Any, permission: Any) -> Any:
        """The ``rows`` that ``user`` holds ``permission`` on: ``user_has`` for many."""
        return allowed(rows, user, permission)

    @staticmethod
    def rights(
        rows: Any, user: Any, *, readable: bool = False
    ) -> dict[Any, frozenset[Any]]:
        """Everything ``user`` may do with each of the loaded ``rows``, by ID.

        ``readable`` says that they come from a list of what ``user`` can read.
        """
        return rights(rows, user, readable=readable)

    @staticmethod
    def filter_retrievable(
        model: Any,
        user: Any,
        *,
        corpus_id: Any = None,
        document_id: Any = None,
        history: bool = False,
    ) -> Any:
        """Return the ``Annotation`` or ``Relationship`` rows a search may rank.

        A search finds what its caller can already list in the same scope:
        the corpus view inside a corpus, the cross-corpus listing outside
        one. Every search surface (vector stores, agent tools, MCP, GraphQL)
        starts from this queryset and may only narrow it. The rule itself is
        ``authorization/retrieval.py``.
        """
        return retrievable(
            model, user, corpus_id=corpus_id, document_id=document_id, history=history
        )

    @staticmethod
    def retrieval_documents(
        user: Any,
        *,
        corpus_id: Any = None,
        document_id: Any = None,
        history: bool = False,
    ) -> Any:
        """Return the documents ``filter_retrievable`` draws its rows from."""
        return source_documents(
            user, corpus_id=corpus_id, document_id=document_id, history=history
        )

    @staticmethod
    def user_has(
        instance: Any,
        user: Any,
        permission: Any,
    ) -> bool:
        """Return ``True`` iff ``user`` holds ``permission`` on ``instance``.

        Companion to ``require_permission``: the same gate (``authorization/__init__.py::may``),
        which only asks here. It returns a plain ``bool`` for resolvers
        that need a yes/no without producing an error string. Use this when
        the answer feeds a UI-state field (e.g. ``can_edit_summary``,
        ``can_create_labels``) rather than gating a mutation.

        Resolvers and tools MUST NOT call ``Model.objects.user_can`` /
        ``obj.user_can`` directly — that is Tier-0 and forbidden in
        ``config/graphql/`` (see
        ``opencontractserver/tests/architecture/test_graphql_service_layer.py``).
        """
        return may(user, instance, permission, attempt=False)

    @staticmethod
    def require_permission(
        instance: Any,
        user: Any,
        permission: Any,
        *,
        error_message: str | None = None,
    ) -> str:
        """Return ``""`` when ``user`` holds ``permission`` on ``instance``.

        Otherwise return a human-readable denial string. Services use the
        return value directly as the ``error`` field of a
        ``ServiceResult``::

            error = cls.require_permission(corpus, user, PermissionTypes.UPDATE)
            if error:
                return ServiceResult.failure(error)

        ``error_message`` overrides the default denial string; it is
        ignored when the check passes. The refusal goes into the audit trail.

        **Truthiness inversion.** The return value is **falsy on grant,
        truthy on denial** — the inverse of the legacy
        ``if user_can(...)`` idiom this helper replaced. The idiomatic
        consumer-side pattern in ``config/graphql/`` is therefore::

            if BaseService.require_permission(obj, user, PermissionTypes.X):
                return Mutation(ok=False, message="...")

        Read as "if denied, bail". Engineers cross-reading old and new
        code should not transcribe ``if user_can(...)`` to
        ``if require_permission(...)`` directly — that flips the gate.
        Use ``BaseService.user_has`` when you need a True/False answer
        with the legacy direction (boolean grant) — e.g. for UI-state
        fields like ``can_edit_summary``.
        """
        if may(user, instance, permission):
            return ""
        if error_message is not None:
            return error_message
        # ``permission`` is typically a PermissionTypes enum, but fall back to
        # its string form so a plain-string permission cannot raise here.
        action = getattr(permission, "value", permission)
        return f"Permission denied: cannot {action} this {type(instance).__name__}"

    @classmethod
    def require_deletable(cls, instance: Any, user: Any) -> str:
        """Return ``""`` unless deleting ``instance`` deletes something that must stay.

        Ask ``require_permission`` for DELETE first. This is about what the database
        deletes along with it: a legal hold on a document also keeps the results of a
        run and the records of a corpus about it, and its links to other documents
        (``authorization/deletion.py``).
        Truthy on denial, like ``require_permission``.
        """
        return cls.require_all_deletable([instance], user)

    @staticmethod
    def require_all_deletable(rows: Any, user: Any) -> str:
        """``require_deletable`` for all ``rows`` of one model, with the same queries."""
        kept = reaching_a_hold(user, rows)
        if kept is None:
            return ""
        refused(user, kept, PermissionTypes.DELETE)
        return "This cannot be deleted, because records in it have to be kept."

    @staticmethod
    def clamp_pagination(
        limit: int | None,
        offset: int | None,
        *,
        default: int,
        maximum: int,
    ) -> tuple[int, int]:
        """Normalise a caller-supplied ``(limit, offset)`` into safe bounds.

        Returns ``(effective_limit, effective_offset)`` where the limit is
        clamped to ``1 <= limit <= maximum`` (falling back to ``default`` when
        ``None`` or non-positive) and the offset is floored at ``0``. Shared by
        the paginated admin/diagnostics list services so the clamping rule has a
        single definition instead of being re-derived per resolver.
        """
        if limit is None or limit <= 0:
            effective_limit = default
        else:
            effective_limit = limit
        effective_limit = min(effective_limit, maximum)
        effective_offset = max(offset or 0, 0)
        return effective_limit, effective_offset

    @staticmethod
    def log_action(action: str, instance: Any, user: Any, **extra: Any) -> None:
        """Emit a structured who-did-what-to-which-object log line.

        Args:
            action: Verb describing the operation (e.g. ``"Created"``).
            instance: The affected model instance.
            user: The acting user.
            **extra: Additional ``key=value`` context appended to the line.
        """
        suffix = (
            " " + " ".join(f"{key}={value!r}" for key, value in extra.items())
            if extra
            else ""
        )
        logger.info(
            "%s %s(id=%s) by user=%s%s",
            action,
            type(instance).__name__,
            getattr(instance, "pk", None),
            getattr(user, "id", user),
            suffix,
        )

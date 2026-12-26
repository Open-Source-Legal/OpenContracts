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
    is_readable,
    log_denial,
    lookup_all,
)
from opencontractserver.shared.services.conventions import get_for_user_or_none

logger = logging.getLogger(__name__)


class BaseService:
    """Base class for all service-layer services."""

    @staticmethod
    def get_or_none(
        model: Any,
        pk: Any,
        user: Any,
        permission: Any = None,
        *,
        request: Any = None,
    ) -> Any | None:
        """IDOR-safe single-object lookup.

        Thin delegate to ``conventions.get_for_user_or_none`` — see that
        function for the full contract. ``permission`` defaults to
        ``PermissionTypes.READ`` when omitted.
        """
        return get_for_user_or_none(model, pk, user, permission, request=request)

    @staticmethod
    def get_all_or_none(model: Any, pks: Any, user: Any, permission: Any) -> Any | None:
        """A queryset of the rows with ``pks``, or ``None`` if one of them is missing
        or does not allow ``permission``. For batches that must not stop half-way."""
        return lookup_all(model.objects, pks, user, permission)

    @staticmethod
    def is_readable(model: Any, pk: Any, user: Any) -> bool:
        """Whether ``get_or_none`` finds the row, in one query and without it."""
        return is_readable(model.objects, pk, user)

    @staticmethod
    def filter_visible(
        model: Any,
        user: Any,
        *,
        request: Any = None,
        **kwargs: Any,
    ) -> Any:
        """Return ``model`` rows visible to ``user`` (permission-filtered).

        Delegates to the model's ``visible_to_user`` manager method, which
        encodes the per-model READ visibility rules.

        ``request`` is accepted for API consistency with ``get_or_none`` /
        ``require_permission`` (every public service method takes an optional
        ``request`` so the request-scoped permission cache can be threaded).
        It is not yet forwarded — the ``visible_to_user`` manager API does not
        currently accept it — and will be threaded in once that API supports
        it.

        Extra ``**kwargs`` are passed straight through to the manager's
        ``visible_to_user`` call. This supports per-model performance knobs
        (e.g. ``Document.objects.visible_to_user(user, lightweight=True)``)
        without leaking the Tier-0 attribute name into ``config/graphql/``.
        """
        return model.objects.visible_to_user(user, **kwargs)

    @staticmethod
    def filter_visible_qs(
        queryset: Any,
        user: Any,
        *,
        request: Any = None,
        **kwargs: Any,
    ) -> Any:
        """Intersect ``queryset`` with ``user``'s visible rows in one SQL pass.

        Use this in ``DjangoObjectType.get_queryset`` overrides and field
        resolvers that start from an existing queryset or
        ``RelatedManager``. ``filter_visible`` re-fetches the model's full
        visible set and intersects via ``pk__in=<subquery>``; this helper
        chains the queryset's own ``visible_to_user`` instead, keeping the
        whole filter as a single ``WHERE`` expression tree (no correlated
        subquery over the full model table).

        Fail-closed on input: a queryset/manager whose *queryset* lacks
        ``visible_to_user`` raises ``TypeError`` rather than passing the
        rows through unfiltered. Models built on ``PermissionManager`` /
        ``PermissionedTreeQuerySet`` (and the per-app managers that wrap a
        ``visible_to_user``-aware QuerySet) hit the chained-filter path.
        Models that keep the bare ``BaseVisibilityManager`` (``UserExport``,
        ``UserImport``, ``CorpusAction``, ...) do NOT — their manager has the
        method but its plain ``QuerySet`` does not — so their related
        managers must go through ``filter_visible(Model, ...).filter(
        pk__in=...)`` instead. Anything else is a wiring bug, and a
        permission gate must surface that loudly instead of leaking every
        row.

        ``request`` is accepted for API parity with ``filter_visible`` (see
        that method for the threading rationale — same caveat applies).
        """
        # ``.all()`` normalises a RelatedManager to a QuerySet while
        # preserving the parent FK filter; on an already-resolved
        # QuerySet it returns a cheap clone. The guard runs on the
        # normalised queryset, not the manager: a ``BaseVisibilityManager``
        # related manager has ``visible_to_user`` itself but hands back a
        # plain ``QuerySet`` that does not, and checking the manager would
        # let that case through to an ``AttributeError`` instead of the
        # documented fail-closed ``TypeError``.
        normalised = getattr(queryset, "all", None)
        resolved = normalised() if callable(normalised) else queryset
        if not hasattr(resolved, "visible_to_user"):
            # SECURITY (fail-closed): this fires for an input that is not a
            # permissioned QuerySet (a plain list, a prefetched cache, a
            # custom proxy, or a bare ``BaseVisibilityManager`` model's
            # related manager). Returning the input unchanged here would
            # silently emit unfiltered rows — a latent IDOR — so we raise
            # instead. Audit the caller: pass a ``visible_to_user``-aware
            # queryset/manager, or use ``filter_visible(Model, ...)``.
            raise TypeError(
                "filter_visible_qs received an object without a "
                f"`visible_to_user` method ({type(queryset).__name__!r}); "
                "refusing to return unfiltered rows. Pass a permissioned "
                "QuerySet/manager, or use BaseService.filter_visible(Model, "
                "user, ...)."
            )
        # ``request`` is intentionally NOT forwarded to
        # ``visible_to_user``: the Tier-2 permission cache attached to
        # ``request`` is keyed by (user, instance, perm) for single-object
        # checks (``user_has`` / ``require_permission``), not queryset
        # filters. Same silent-drop semantics as ``filter_visible`` above.
        return resolved.visible_to_user(user, **kwargs)

    @staticmethod
    def allowed(rows: Any, user: Any, permission: Any) -> Any:
        """The ``rows`` that ``user`` holds ``permission`` on: ``user_has`` for many."""
        from opencontractserver.shared.services.authorization.policies import allowed

        return allowed(rows, user, permission)

    @staticmethod
    def rights(rows: Any, user: Any) -> dict[Any, set[Any]]:
        """Everything ``user`` may do with each of the loaded ``rows``, by ID."""
        from opencontractserver.shared.services.authorization.policies import rights

        return rights(rows, user)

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
        from opencontractserver.shared.services.authorization.retrieval import (
            retrievable,
        )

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
        from opencontractserver.shared.services.authorization.retrieval import (
            source_documents,
        )

        return source_documents(
            user, corpus_id=corpus_id, document_id=document_id, history=history
        )

    @staticmethod
    def user_has(
        instance: Any,
        user: Any,
        permission: Any,
        *,
        request: Any = None,
    ) -> bool:
        """Return ``True`` iff ``user`` holds ``permission`` on ``instance``.

        Companion to ``require_permission`` — same delegation to the model
        manager's ``user_can``, but returns a plain ``bool`` for resolvers
        that need a yes/no without producing an error string. Use this when
        the answer feeds a UI-state field (e.g. ``can_edit_summary``,
        ``can_create_labels``) rather than gating a mutation.

        Resolvers and tools MUST NOT call ``Model.objects.user_can`` /
        ``obj.user_can`` directly — that is Tier-0 and forbidden in
        ``config/graphql/`` (see
        ``opencontractserver/tests/architecture/test_graphql_service_layer.py``).
        """
        manager = type(instance).objects
        return manager.user_can(user, instance, permission, request=request)

    @staticmethod
    def require_permission(
        instance: Any,
        user: Any,
        permission: Any,
        *,
        request: Any = None,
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
        ignored when the check passes.

        The model's manager MUST implement ``user_can`` (see
        ``conventions.get_for_user_or_none`` for the same contract).

        **Truthiness inversion.** The return value is **falsy on grant,
        truthy on denial** — the inverse of the legacy
        ``if user_can(...)`` idiom this helper replaced. The idiomatic
        consumer-side pattern in ``config/graphql/`` is therefore::

            if BaseService.require_permission(obj, user, PermissionTypes.X,
                                              request=info.context):
                return Mutation(ok=False, message="...")

        Read as "if denied, bail". Engineers cross-reading old and new
        code should not transcribe ``if user_can(...)`` to
        ``if require_permission(...)`` directly — that flips the gate.
        Use ``BaseService.user_has`` when you need a True/False answer
        with the legacy direction (boolean grant) — e.g. for UI-state
        fields like ``can_edit_summary``.
        """
        if BaseService.user_has(instance, user, permission, request=request):
            return ""
        log_denial(user, instance, permission)
        if error_message is not None:
            return error_message
        # ``permission`` is typically a PermissionTypes enum, but fall back to
        # its string form so a plain-string permission cannot raise here.
        action = getattr(permission, "value", permission)
        return f"Permission denied: cannot {action} this {type(instance).__name__}"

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

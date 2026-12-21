"""Ethical walls at the authorization choke points.

A wall (``walls.models.Wall``) takes access away and overrides every other
rule here: creator, public flag, direct grant, group grant. Nothing in this
module does anything unless ``WALLS_ENFORCE_WALLS`` is on; with it off no
query changes and no query is added.

``standard.authorized`` and ``standard.can_access`` call in here, so every
visibility rule built on them inherits walls. Two kinds of rule need more:

* a rule that shows a row for a reason of its own ("the user wrote it");
* a rule that lets membership of a readable corpus stand in for READ on the
  document, which would otherwise let a wall around a single document leak.

Both call :func:`scoped` / :func:`scoped_rows`. See
``docs/permissioning/ethical_walls.md``.
"""

from __future__ import annotations

from typing import Any

from django.db.models import Model, Q

from opencontractserver.types.enums import PermissionTypes as P
from walls import barriers

from .actions import ALL, CRUD, VERBS

_REQUEST_CACHE_ATTR = "_ethical_wall_checks"


def _codenames(model: type[Model], permission: P) -> list[str]:
    """Permission codenames a check for ``permission`` depends on."""
    if permission == P.ALL:
        actions = sorted(ALL, key=lambda action: action.value)
    elif permission == P.CRUD:
        actions = sorted(CRUD, key=lambda action: action.value)
    else:
        actions = [P.UPDATE if permission == P.EDIT else permission]
    name = model._meta.model_name
    return [f"{VERBS[action]}_{name}" for action in actions if action in VERBS]


def fence(model: type[Model], user: Any, action: P) -> Q | None:
    """``Q`` to AND onto an "allowed" predicate for ``model``.

    ``None`` when walls do not apply, so callers leave their query untouched.
    """
    if not barriers.enforced_for(user):
        return None
    fenced = Q()
    for codename in _codenames(model, action):
        fenced &= ~barriers.blocked_q(user, model, codename)
    return fenced


def fenced(allowed: Q, model: type[Model], user: Any, action: P) -> Q:
    """``allowed``, minus the rows a wall keeps ``user`` away from."""
    extra = fence(model, user, action)
    return allowed if extra is None else allowed & extra


def walled(user: Any, instance: Model, permission: P, *, request: Any = None) -> bool:
    """Whether a wall stands between ``user`` and ``instance`` for ``permission``.

    Costs one query when walls are enforced, none otherwise. The answer is
    remembered on ``request`` when one is supplied.
    """
    if instance.pk is None or not barriers.enforced_for(user):
        return False
    key = (
        getattr(user, "pk", None),
        instance._meta.label_lower,
        instance.pk,
        permission.value,
    )
    cache = _request_cache(request)
    if cache is not None and key in cache:
        return cache[key]
    result = bool(
        barriers.blocked_codenames(
            user, instance, _codenames(type(instance), permission)
        )
    )
    if cache is not None:
        cache[key] = result
    return result


def scope_fence(
    user: Any, *, corpus: str | None = None, document: str | None = None
) -> Q | None:
    """``Q`` that drops rows whose corpus or document is walled off.

    ``corpus`` and ``document`` are lookups from the row being filtered to its
    corpus and document. Use this where a rule lets a user see a row for a
    reason of its own (typically "they wrote it") without asking whether they
    may still read the matter it belongs to. ``None`` when walls do not apply.
    """
    if not barriers.enforced_for(user):
        return None
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document

    outside = Q()
    for lookup, model in ((corpus, Corpus), (document, Document)):
        if lookup is None:
            continue
        codename = _codenames(model, P.READ)[0]
        walled_off = model._base_manager.filter(
            barriers.blocked_q(user, model, codename)
        ).values("pk")
        outside &= ~Q(**{f"{lookup}__in": walled_off})
    return outside


def scoped(allowed: Q, user: Any, **lookups: str | None) -> Q:
    """``allowed``, minus rows that belong to a walled-off corpus or document."""
    extra = scope_fence(user, **lookups)
    return allowed if extra is None else allowed & extra


def fenced_rows(rows: Any, user: Any, action: P = P.READ) -> Any:
    """``rows`` without the ones a wall keeps ``user`` away from."""
    extra = fence(rows.model, user, action)
    return rows if extra is None else rows.filter(extra)


def scoped_rows(rows: Any, user: Any, **lookups: str | None) -> Any:
    """``rows`` without those whose corpus or document is walled off.

    Use it wherever membership of a readable corpus stands in for READ on the
    document itself, so that a wall around one document still holds.
    """
    extra = scope_fence(user, **lookups)
    return rows if extra is None else rows.filter(extra)


def scope_walled(user: Any, *parents: Model | None, request: Any = None) -> bool:
    """Whether any of a row's parents (corpus, document) is walled off."""
    return any(
        walled(user, parent, P.READ, request=request)
        for parent in parents
        if parent is not None
    )


def _request_cache(request: Any) -> dict | None:
    if request is None:
        return None
    cache = getattr(request, _REQUEST_CACHE_ATTR, None)
    if cache is None:
        cache = {}
        try:
            setattr(request, _REQUEST_CACHE_ATTR, cache)
        except AttributeError:  # an object that cannot carry attributes
            return None
    return cache


def register_cascades() -> None:
    """Declare which parents pass their walls on to which children.

    A wall around a corpus also covers the documents filed in it (current,
    undeleted paths), so screening someone from a matter screens them from
    its documents without listing each one. Everything keyed off document or
    corpus READ (annotations, notes, threads) follows from that.
    """
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document, DocumentPath

    def documents_in(corpus_pks: Any) -> Q:
        return Q(
            pk__in=DocumentPath.objects.filter(
                corpus_id__in=corpus_pks, is_current=True, is_deleted=False
            ).values("document_id")
        )

    barriers.register_cascade(Document, Corpus, via=documents_in)

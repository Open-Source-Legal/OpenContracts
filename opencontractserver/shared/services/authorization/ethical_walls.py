"""Ethical walls at the authorization choke points.

A wall (``walls.models.Wall``) takes access away and overrides every other
rule here: creator, public flag, direct grant, group grant. Nothing in this
module does anything unless ``WALLS_ENFORCE_WALLS`` is on; with it off no
query changes and no query is added.

``standard.authorized`` and ``standard.can_access`` call in here, so every
visibility rule built on them inherits walls. Two kinds of rule need more:

* a rule that lets membership of a readable corpus stand in for READ on the
  document starts from ``corpuses.covered_paths``, which applies the wall
  around a single document;
* a rule that lets someone in for a reason of its own ("the user wrote it",
  "the user moderates it") adds :func:`scope_fence` or :func:`scope_walled`.

See ``docs/permissioning/ethical_walls.md``.
"""

from __future__ import annotations

from typing import Any

from django.db.models import Model, Q, QuerySet
from walls import barriers

from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.types.enums import PermissionTypes as P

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


def fence(model: type[Model], user: Any, action: P = P.READ) -> Q:
    """``Q`` matching the rows of ``model`` that no wall keeps ``user`` away from.

    Empty when walls do not apply, and an empty ``Q`` leaves a query as it is.
    """
    if not barriers.enforced_for(user):
        return Q()
    return ~barriers.blocked_any_q(user, model, _codenames(model, action))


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
    model = type(instance)
    blocked = barriers.blocked_any_q(user, model, _codenames(model, permission))
    row = without_tree_walk(model._base_manager.filter(pk=instance.pk))
    result = row.filter(blocked).exists()
    if cache is not None:
        cache[key] = result
    return result


def walled_rows(model: type[Model], user: Any) -> QuerySet:
    """The rows of ``model`` that a wall keeps ``user`` from reading."""
    if not barriers.enforced_for(user):
        return model._base_manager.none()
    blocked = barriers.blocked_any_q(user, model, _codenames(model, P.READ))
    return without_tree_walk(model._base_manager.filter(blocked))


def scope_fence(
    user: Any,
    *,
    corpus: str | None = None,
    document: str | None = None,
    label_set: str | None = None,
) -> Q:
    """``Q`` matching rows whose corpus, document and label set are not walled off.

    Each argument is the lookup from the row being filtered to that parent. Use
    this where a rule lets a user see a row without asking whether they may still
    read the matter it belongs to. Empty when walls do not apply.
    """
    outside = Q()
    if not barriers.enforced_for(user):
        return outside
    from opencontractserver.annotations.models import LabelSet
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document

    parents = ((corpus, Corpus), (document, Document), (label_set, LabelSet))
    for lookup, model in parents:
        if lookup is not None:
            outside &= ~Q(**{f"{lookup}__in": walled_rows(model, user).values("pk")})
    return outside


def scope_walled(user: Any, row: Model, **lookups: str) -> bool:
    """Whether the corpus or document ``row`` belongs to is walled off.

    The single-object form of :func:`scope_fence`, with the same lookups. Costs
    one query when walls are enforced, none otherwise.
    """
    if not barriers.enforced_for(user):
        return False
    rows = type(row)._base_manager.filter(pk=row.pk)
    return not rows.filter(scope_fence(user, **lookups)).exists()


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
                corpus_id__in=without_tree_walk(corpus_pks),
                is_current=True,
                is_deleted=False,
            ).values("document_id")
        )

    barriers.register_cascade(Document, Corpus, via=documents_in)

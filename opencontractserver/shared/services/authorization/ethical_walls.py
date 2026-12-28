"""Ethical walls at the authorization choke points.

A wall (``walls.models.Wall``) takes access away and overrides every other
rule here: creator, public flag, direct grant, group grant. Nothing in this
module does anything unless ``WALLS_ENFORCE_WALLS`` is on; with it off no
query changes and no query is added. With it on, one short query finds out what
walls take away from the user (:func:`_taken_away`). Where that is nothing, the
queries stay as they are too.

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

import asyncio
from typing import Any

from django.apps import apps
from django.db.models import Model, Q, QuerySet
from walls import barriers

from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.shared.request_memo import current_scope, request_memo
from opencontractserver.types.enums import PermissionTypes as P

from .actions import VERBS, components


def _codenames(model: type[Model], action: P) -> frozenset[str]:
    """The permissions ``action`` takes. Nobody changes what they cannot read."""
    actions = {P.READ, *components(action)}
    name = model._meta.model_name
    return frozenset(f"{VERBS[needed]}_{name}" for needed in actions if needed in VERBS)


def _taken_away(user: Any, request: Any = None) -> frozenset[str | None] | None:
    """Codenames of the permissions that some wall takes from ``user`` somewhere.

    ``None`` in the set stands for a wall that takes all of them. A screen counts for
    the people on it, a restricted wall for everyone who is not.

    The answer is worth a query only where it is remembered, for a request or for one
    decision (``request_memo``). Without either, or inside an event loop, where a query
    fails, nobody asks. The result is then ``None``: any wall may count.
    """
    if not barriers.enforced_for(user):
        return frozenset()
    scope = request or current_scope()
    memo = request_memo(scope, "ethical walls of a user")
    key = _person(user)
    if key not in memo:
        if scope is None or _in_event_loop():
            return None
        walls = barriers.applicable_walls(user).order_by()
        names = walls.values_list("permissions__codename", flat=True)
        memo[key] = frozenset(names.distinct())
    return memo[key]


def _person(user: Any) -> tuple[bool, Any]:
    """A visitor can be on a screen, under the "Anonymous" account. Nobody cannot."""
    return user is None, getattr(user, "pk", None)


def _in_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def applies(user: Any, model: type[Model], action: P = P.READ) -> bool:
    """Whether a wall may keep ``user`` from doing this to some ``model`` row."""
    taken = _taken_away(user)
    if not taken:
        return taken is None
    return not taken.isdisjoint({None, *_codenames(model, action)})


def is_named(user: Any, model: type[Model], action: P) -> bool:
    """Whether a wall for ``user`` names this permission of ``model`` itself."""
    taken = _taken_away(user)
    return taken is None or not taken.isdisjoint(_codenames(model, action))


def fence(model: type[Model], user: Any, action: P = P.READ) -> Q:
    """``Q`` matching the rows of ``model`` that no wall keeps ``user`` away from.

    Empty when walls do not apply, and an empty ``Q`` leaves a query as it is.
    """
    if not applies(user, model, action):
        return Q()
    return ~barriers.blocked_any_q(user, model, _codenames(model, action))


def walled(user: Any, instance: Model, permission: P, *, request: Any = None) -> bool:
    """Whether a wall stands between ``user`` and ``instance`` for ``permission``.

    A request remembers the answer (``look_up_walls``).
    """
    if instance.pk is None:
        return False
    return _walled(user, type(instance), [instance.pk], permission, request)[0]


def look_up_walls(user: Any, rows: list[Any], actions: Any) -> None:
    """Remember the answers of ``walled`` for all ``rows`` of one model at once."""
    pks = list({row.pk for row in rows} - {None})
    for action in actions if pks else ():
        _walled(user, type(rows[0]), pks, action, None)


def _walled(
    user: Any, model: type[Model], pks: list[Any], permission: P, request: Any
) -> list[bool]:
    """For each ID whether a wall stands before it. At most one query.

    Permissions that no wall names share one answer: what the walls say that take
    everything.
    """
    taken = _taken_away(user, request)
    if taken == frozenset():
        return [False] * len(pks)
    names = _codenames(model, permission)
    if taken is not None:
        names &= taken
        if not names and None not in taken:
            return [False] * len(pks)
    memo = request_memo(request or current_scope(), "ethical walls")
    place = (_person(user), model._meta.label_lower, names)
    unknown = [pk for pk in pks if (*place, pk) not in memo]
    if unknown:
        blocked = barriers.blocked_any_q(user, model, names)
        rows = without_tree_walk(model._base_manager.filter(pk__in=unknown))
        closed = set(rows.filter(blocked).values_list("pk", flat=True))
        memo.update({(*place, pk): pk in closed for pk in unknown})
    return [memo[*place, pk] for pk in pks]


def walled_rows(model: type[Model], user: Any, action: P = P.READ) -> QuerySet:
    """The rows of ``model`` that a wall keeps ``user`` from reading, or changing."""
    if not applies(user, model, action):
        return model._base_manager.none()
    blocked = barriers.blocked_any_q(user, model, _codenames(model, action))
    return without_tree_walk(model._base_manager.filter(blocked))


def scope_fence(
    user: Any,
    action: P = P.READ,
    /,
    *,
    corpus: str | None = None,
    document: str | None = None,
    label_set: str | None = None,
) -> Q:
    """``Q`` matching rows whose corpus, document and label set are not walled off.

    Each argument is the lookup from the row being filtered to that parent. Use
    this where a rule lets a user see a row without asking whether they may still
    read the matter it belongs to, or whether a legal hold forbids to change it.
    Empty when walls do not apply.
    """
    outside = Q()
    from opencontractserver.annotations.models import LabelSet
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document

    parents = ((corpus, Corpus), (document, Document), (label_set, LabelSet))
    for lookup, model in parents:
        if lookup is not None and applies(user, model, action):
            walled = walled_rows(model, user, action)
            outside &= ~Q(**{f"{lookup}__in": walled.values("pk")})
    return outside


def scope_walled(user: Any, row: Model, **lookups: str) -> bool:
    """Whether the corpus or document ``row`` belongs to is walled off.

    The single-object form of :func:`scope_fence`, with the same lookups.
    """
    outside = scope_fence(user, **lookups)
    if not outside:
        return False
    return not type(row)._base_manager.filter(outside, pk=row.pk).exists()


# Rows that keep rights of their own (their creator, grants, a public flag) though
# they are about a matter, and the lookups from the row to that matter.
_ABOUT_A_MATTER = {
    "agents.AgentActionResult": {"corpus": "corpus_action__corpus"},
    "analyzer.Analysis": {"corpus": "analyzed_corpus"},
    "conversations.ChatMessage": {
        "corpus": "conversation__chat_with_corpus",
        "document": "conversation__chat_with_document",
    },
    "annotations.LabelSet": {"corpus": "corpus"},
    "badges.Badge": {"corpus": "corpus"},
    "conversations.Conversation": {
        "corpus": "chat_with_corpus",
        "document": "chat_with_document",
    },
    "corpuses.Artifact": {"corpus": "corpus"},
    "corpuses.CorpusAction": {"corpus": "corpus"},
    "corpuses.CorpusActionExecution": {"corpus": "corpus", "document": "document"},
    "documents.DocumentAnalysisRow": {"document": "document"},
    "extracts.Column": {"corpus": "fieldset__corpus"},
    "extracts.Datacell": {"corpus": "extract__corpus", "document": "document"},
    "extracts.Extract": {"corpus": "corpus"},
    "extracts.Fieldset": {"corpus": "corpus"},
    "feedback.UserFeedback": {
        "corpus": "commented_annotation__corpus",
        "document": "commented_annotation__document",
    },
}


# Runs that may have no corpus: (their corpus, their documents).
_RUNS = {
    "analyzer.Analysis": ("analyzed_corpus", "analyzed_documents"),
    "extracts.Extract": ("corpus", "documents"),
}


def register_cascades() -> None:
    """Declare which parents pass their walls on to which children.

    A wall around a corpus also covers the documents filed in it, so screening
    someone from a matter screens them from its documents without listing each
    one. Trash and earlier versions count: a document ID belongs to one corpus
    for good. Everything keyed off document or corpus READ (annotations, notes,
    threads) follows from that. What people made about the matter with rights of
    its own is listed above.

    A run without a corpus is about its documents, so a wall around one of them
    closes it. In a corpus the wall covers that document's results only.
    """
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document, DocumentPath

    def documents_in(corpus_pks: Any) -> Q:
        return Q(
            pk__in=DocumentPath.objects.filter(corpus_id__in=corpus_pks).values(
                "document_id"
            )
        )

    def run_about(model: type[Model], corpus: str, documents: str) -> Any:
        def runs(document_pks: Any) -> Q:
            about = model._base_manager.filter(**{f"{documents}__in": document_pks})
            return Q(**{f"{corpus}__isnull": True, "pk__in": about.values("pk")})

        return runs

    barriers.register_cascade(Document, Corpus, via=documents_in)
    parents: dict[str, type[Model]] = {"corpus": Corpus, "document": Document}
    for label, lookups in _ABOUT_A_MATTER.items():
        for parent, lookup in lookups.items():
            barriers.register_cascade(
                apps.get_model(label), parents[parent], via=lookup
            )
    for label, (corpus, documents) in _RUNS.items():
        model = apps.get_model(label)
        barriers.register_cascade(
            model, Document, via=run_about(model, corpus, documents)
        )

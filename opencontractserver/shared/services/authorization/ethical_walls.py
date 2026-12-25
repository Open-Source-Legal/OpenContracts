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

from django.apps import apps
from django.db.models import Model, Q, QuerySet
from walls import barriers

from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.shared.request_memo import request_memo
from opencontractserver.types.enums import PermissionTypes as P

from .actions import ALL, CRUD, VERBS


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
    memo = request_memo(request, "ethical walls")
    if key in memo:
        return memo[key]
    model = type(instance)
    blocked = barriers.blocked_any_q(user, model, _codenames(model, permission))
    row = without_tree_walk(model._base_manager.filter(pk=instance.pk))
    memo[key] = row.filter(blocked).exists()
    return memo[key]


def walled_rows(model: type[Model], user: Any, action: P = P.READ) -> QuerySet:
    """The rows of ``model`` that a wall keeps ``user`` from reading.

    With another ``action`` also those where a wall takes that one away.
    """
    if not barriers.enforced_for(user):
        return model._base_manager.none()
    names = {*_codenames(model, P.READ), *_codenames(model, action)}
    blocked = barriers.blocked_any_q(user, model, names)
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
    if not barriers.enforced_for(user):
        return outside
    from opencontractserver.annotations.models import LabelSet
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document

    parents = ((corpus, Corpus), (document, Document), (label_set, LabelSet))
    for lookup, model in parents:
        if lookup is not None:
            walled = walled_rows(model, user, action)
            outside &= ~Q(**{f"{lookup}__in": walled.values("pk")})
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

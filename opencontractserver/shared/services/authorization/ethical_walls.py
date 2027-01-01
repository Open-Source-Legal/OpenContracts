"""Ethical walls at the authorization choke points.

A wall (``walls.models.Wall``) takes access away and overrides every other
rule here: creator, public flag, direct grant, group grant. Nothing in this
module does anything unless ``WALLS_ENFORCE_WALLS`` is on; with it off no
query changes and no query is added. With it on, one short query finds out what
walls take away from the user (:func:`_taken_away`). Where that is nothing, the
queries stay as they are too.

``policies`` asks about the wall around the row itself, for every model and action.
``standard.authorized`` and ``standard.can_access`` call in here for what a rule asks about
parents, so every rule built on them inherits walls. Two kinds of rule need more:

* a rule that lets membership of a readable corpus stand in for READ on the
  document starts from ``corpuses.covered_paths``, which applies the wall
  around a single document;
* a rule that lets someone in for a reason of its own ("the user wrote it",
  "the user moderates it") adds :func:`scope_fence` or :func:`scope_walled`.

See ``docs/permissioning/ethical_walls.md``.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from typing import Any

from django.apps import apps
from django.contrib.auth.models import Permission
from django.db.models import SET_NULL, Model, Q, QuerySet
from walls import barriers
from walls.ctypes import get_content_type
from walls.models import Wall, WallObject

from opencontractserver.annotations.models import LabelSet
from opencontractserver.constants.permissioning import MAX_WALLED_IDS
from opencontractserver.conversations.models import Conversation
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.shared.audit_actor import upload_token
from opencontractserver.shared.db_utils import in_event_loop, without_tree_walk
from opencontractserver.shared.request_memo import current_scope, request_memo
from opencontractserver.types.enums import PermissionTypes as P

from .actions import VERBS, components


def _codenames(model: type[Model], action: P) -> frozenset[str]:
    """The permissions ``action`` takes. Nobody changes what they cannot read."""
    actions = {P.READ, *components(action)}
    name = model._meta.model_name
    return frozenset(f"{VERBS[needed]}_{name}" for needed in actions if needed in VERBS)


def _whose(user: Any) -> Any:
    """The person whose walls count when a rule asks about ``user``.

    What a worker uploads belongs to the owner of the corpus, and the rules on the way ask
    about the owner. A wall keeps people out, and it is the worker that comes in.
    """
    token = upload_token()
    if token is None or user is None or not barriers.enforced_for(None):
        return user
    return token.worker_account.user if user.pk == token.corpus.creator_id else user


def _taken_away(user: Any) -> frozenset[str | None] | None:
    """Codenames of the permissions that some wall takes from ``user`` somewhere.

    ``None`` in the set stands for a wall that takes all of them. A screen counts for
    the people on it, a restricted wall for everyone who is not.

    The answer is worth a query only where it is remembered, for a request or for one
    decision (``request_memo``). Without either, or inside an event loop, where a query
    fails, nobody asks. The result is then ``None``: any wall may count.
    """
    user = _whose(user)
    if not barriers.enforced_for(user):
        return frozenset()
    memo = request_memo("ethical walls of a user")
    key = _person(user)
    if key not in memo:
        if current_scope() is None or in_event_loop():
            return None
        walls = barriers.applicable_walls(user).order_by()
        names = walls.values_list("permissions__codename", flat=True)
        memo[key] = frozenset(names.distinct())
    return memo[key]


def _person(user: Any) -> tuple[bool, Any]:
    """A visitor can be on a screen, under the "Anonymous" account. Nobody cannot."""
    return user is None, getattr(user, "pk", None)


def walls_for(user: Any) -> list[int]:
    """The IDs of the walls in the way of ``user``. Numbers that are kept longer than a
    request hold for as long as these are the same."""
    user = _whose(user)
    if not barriers.enforced_for(user):
        return []
    return list(
        barriers.applicable_walls(user).order_by("pk").values_list("pk", flat=True)
    )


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
    return ~_among(_closed(user, model, action))


def walled(user: Any, instance: Model, permission: P) -> bool:
    """Whether a wall stands between ``user`` and ``instance`` for ``permission``.

    A request remembers the answer (``look_up_walls``).
    """
    if instance.pk is None:
        return False
    return _walled(user, type(instance), [instance.pk], permission)[0]


def unwalled(user: Any, rows: Iterable[Any]) -> list[Any]:
    """Those of loaded ``rows``, of one model, that no wall keeps ``user`` from reading."""
    rows = list(rows)
    look_up_walls(user, rows, (P.READ,))
    return [row for row in rows if not walled(user, row, P.READ)]


def walled_people(row: Model) -> Q:
    """``Q`` on accounts matching those whom a wall keeps from reading ``row``."""
    codename = f"{VERBS[P.READ]}_{row._meta.model_name}"
    return barriers.WallRing(row).walled_users_q(codename)


def look_up_walls(user: Any, rows: list[Any], actions: Any) -> None:
    """Remember the answers of ``walled`` for all ``rows`` of one model at once."""
    pks = list({row.pk for row in rows} - {None})
    for action in actions if pks else ():
        _walled(user, type(rows[0]), pks, action)


def _walled(user: Any, model: type[Model], pks: list[Any], permission: P) -> list[bool]:
    """For each ID whether a wall stands before it. At most one query.

    Permissions that no wall names share one answer: what the walls say that take
    everything.
    """
    user = _whose(user)
    taken = _taken_away(user)
    if taken == frozenset():
        return [False] * len(pks)
    names = _codenames(model, permission)
    if taken is not None:
        names &= taken
        if not names and None not in taken:
            return [False] * len(pks)
    memo = request_memo("ethical walls")
    place = (_person(user), model._meta.label_lower, names)
    unknown = [pk for pk in pks if (*place, pk) not in memo]
    if unknown:
        blocked = barriers.blocked_any_q(user, model, names)
        rows = without_tree_walk(model._base_manager.filter(pk__in=unknown))
        closed = set(rows.filter(blocked).values_list("pk", flat=True))
        memo.update({(*place, pk): pk in closed for pk in unknown})
    return [memo[*place, pk] for pk in pks]


def _closed(user: Any, model: type[Model], action: P) -> tuple[int, ...] | QuerySet:
    """The IDs of the ``model`` rows that a wall keeps ``user`` from.

    A request looks them up once, where every list and every rule used to repeat the
    subquery. More than ``MAX_WALLED_IDS`` stay a subquery, and so do those of a query
    that is built where nothing is remembered or no query can run.
    """
    user = _whose(user)
    names = _codenames(model, action)
    memo = request_memo("closed rows")
    # Permissions that no wall names share one answer, as in ``_walled``.
    named = names & (_taken_away(user) or names)
    key = (_person(user), model._meta.label_lower, named)
    if memo.get(key) is not None:
        return memo[key]
    blocked = barriers.blocked_any_q(user, model, names)
    rows = without_tree_walk(model._base_manager.filter(blocked)).values("pk")
    if key in memo or current_scope() is None or in_event_loop():
        return rows
    found = rows.order_by().values_list("pk", flat=True)[: MAX_WALLED_IDS + 1]
    memo[key] = ids = tuple(found)
    if len(ids) > MAX_WALLED_IDS:
        memo[key] = None
        return rows
    return ids


def _among(ids: tuple[int, ...] | QuerySet, lookup: str = "pk") -> Q:
    return Q(**{f"{lookup}__in": ids})


def walled_rows(model: type[Model], user: Any, action: P = P.READ) -> QuerySet:
    """The rows of ``model`` that a wall keeps ``user`` from reading, or changing."""
    if not applies(user, model, action):
        return model._base_manager.none()
    closed = _among(_closed(user, model, action))
    return without_tree_walk(model._base_manager.filter(closed))


def closed_to_some_readers(corpus: Corpus, model: type[Model]) -> Q:
    """``Q`` matching the ``model`` rows that a wall keeps a reader of ``corpus`` from.

    For what all of its readers are shown alike, such as a count. A wall that closes the
    corpus itself does not count: whoever is behind it is shown nothing of the corpus.
    """
    if not barriers.enforced_for(None):
        return Q(pk__in=[])
    around = WallObject.objects.filter(
        wall__in=_walls_on_reading(Corpus).values("pk"),
        content_type=get_content_type(Corpus),
        object_pk=str(corpus.pk),
    )
    walls = _walls_on_reading(model).exclude(pk__in=around.values("wall_id"))
    return _behind(list(walls.values_list("pk", flat=True)), model)


def _walls_on_reading(model: type[Model]) -> QuerySet:
    """The walls in force that take READ on ``model`` rows from somebody."""
    read = f"{VERBS[P.READ]}_{model._meta.model_name}"
    named = Q(permissions__isnull=True) | Q(permissions__codename=read)
    return Wall.objects.in_force().filter(named)


def _behind(walls: list[int], model: type[Model]) -> Q:
    """``Q`` matching the ``model`` rows that ``walls`` are around, or around a parent."""
    around = WallObject.objects.filter(
        wall__in=walls, content_type=get_content_type(model)
    )
    closed = Q(pk__in=list(around.values_list("object_pk", flat=True)))
    for parent, via in barriers.cascades_for(model) if walls else ():
        rows = parent._base_manager.filter(_behind(walls, parent))
        pks = without_tree_walk(rows).values("pk")
        closed |= via(pks) if callable(via) else Q(**{f"{via}__in": pks})
    return closed


# What has no rights of its own and answers for its corpus and document, with the lookups
# from the row to what it answers for. The rules of these models ask about the walls around
# all of it, also around the run that made the row.
_MATTER = {"corpus": "corpuses.Corpus", "document": "documents.Document"}
_SOURCES = {
    "created_by_analysis": "analyzer.Analysis",
    "created_by_extract": "extracts.Extract",
}
_PARTS_OF_A_MATTER: dict[str, dict[str, str]] = {
    "annotations.Annotation": {**_MATTER, **_SOURCES},
    "annotations.Relationship": {**_MATTER, **_SOURCES},
    "annotations.CorpusReference": {"corpus": "corpuses.Corpus"},
    "corpuses.CorpusFolder": {"corpus": "corpuses.Corpus"},
    "documents.DocumentRelationship": {
        "corpus": "corpuses.Corpus",
        "source_document": "documents.Document",
        "target_document": "documents.Document",
    },
}


def rows_behind_walls(model: type[Model], user: Any, action: P = P.READ) -> QuerySet:
    """``walled_rows``, and the parts of a matter that is behind one. For the audit
    trail, which gives the reason. It decides nothing."""
    closed = Q(pk__in=walled_rows(model, user, action).values("pk"))
    for lookup, label in _PARTS_OF_A_MATTER.get(model._meta.label, {}).items():
        parent = apps.get_model(label)
        if applies(user, parent, action):
            closed |= _among(_closed(user, parent, action), lookup)
    return without_tree_walk(model._base_manager.filter(closed))


def scope_fence(
    user: Any,
    action: P = P.READ,
    /,
    *,
    corpus: str | None = None,
    document: str | None = None,
    label_set: str | None = None,
    conversation: str | None = None,
) -> Q:
    """``Q`` matching rows whose corpus, document and so on are not walled off.

    Each argument is the lookup from the row being filtered to that parent. Use
    this where a rule lets a user see a row without asking whether they may still
    read the matter it belongs to, or whether a legal hold forbids to change it.
    Empty when walls do not apply.
    """
    outside = Q()

    parents = (
        (corpus, Corpus),
        (document, Document),
        (label_set, LabelSet),
        (conversation, Conversation),
    )
    for lookup, model in parents:
        if lookup is not None and applies(user, model, action):
            outside &= ~_among(_closed(user, model, action), lookup)
    return outside


def scope_walled(user: Any, row: Model, action: P = P.READ, /, **fields: str) -> bool:
    """Whether the corpus or document ``row`` belongs to is walled off.

    The single-object form of :func:`scope_fence`, for foreign keys of ``row`` itself. A
    request remembers the answers, and ``look_up_walls`` of the parents loads them.
    """
    for name in fields.values():
        field: Any = type(row)._meta.get_field(name)
        pk = getattr(row, field.attname)
        if pk is None:
            continue
        if _walled(user, field.related_model, [pk], action)[0]:
            return True
    return False


# Rows that keep rights of their own (their creator, grants, a public flag) though
# they are about a matter, and the lookups from the row to that matter.
_ABOUT_A_MATTER = {
    "agents.AgentActionResult": {"corpus": "corpus_action__corpus"},
    "analyzer.Analysis": {"corpus": "analyzed_corpus"},
    "conversations.ChatMessage": {"conversation": "conversation"},
    "annotations.LabelSet": {"corpus": "corpus"},
    "annotations.Note": {"corpus": "corpus", "document": "document"},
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


# The rules of these take READ on that matter, but for: the same action, or nothing.
_ASKED_OF_THE_MATTER: dict[str, tuple[P, ...]] = {
    "annotations.Note": tuple(VERBS),
    "annotations.LabelSet": (),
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

    def documents_in(corpus_pks: Any) -> Q:
        filed = DocumentPath.objects.filter(corpus_id__in=corpus_pks)
        # The memory of a corpus is a document that is filed nowhere.
        memories = Corpus._base_manager.filter(
            pk__in=corpus_pks, memory_document__isnull=False
        )
        return Q(pk__in=filed.values("document_id")) | Q(
            pk__in=memories.values("memory_document_id")
        )

    def run_about(model: type[Model], corpus: str, documents: str) -> Any:
        def runs(document_pks: Any) -> Q:
            about = model._base_manager.filter(**{f"{documents}__in": document_pks})
            return Q(**{f"{corpus}__isnull": True, "pk__in": about.values("pk")})

        return runs

    barriers.register_cascade(Document, Corpus, via=documents_in)
    parents: dict[str, type[Model]] = {
        "corpus": Corpus,
        "document": Document,
        "conversation": Conversation,
    }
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


def hand_down(parent: Model) -> None:
    """Put the walls around ``parent`` around what outlives it. Before it is deleted.

    ``parent`` is a corpus or a document. These rows were behind its walls through a link
    that goes with it: the documents of a corpus with all versions, runs, conversations,
    notes and label sets. Whether walls are enforced now makes no difference, as when a
    wall goes up.
    """
    reach = [parent]
    if isinstance(parent, Document):  # It is behind the walls of its corpuses too.
        filed_in = Q(document_paths__document=parent) | Q(memory_document=parent)
        reach.extend(Corpus._base_manager.filter(filed_in).distinct())
    walls = _walls_around(reach)
    if not walls:
        return
    documents = Document._base_manager.none()
    if isinstance(parent, Corpus):
        filed = Q(path_records__corpus=parent) | Q(memory_for_corpus=parent)
        documents = Document._base_manager.filter(filed).distinct()
    left = [documents]
    naming: dict[Any, Any] = {}
    for label, lookups in _ABOUT_A_MATTER.items():
        model = apps.get_model(label)
        lookup = lookups.get(parent._meta.model_name or "", "")
        if "__" in lookup or not lookup:
            continue  # It goes with the row in between.
        if model._meta.get_field(lookup).remote_field.on_delete is not SET_NULL:
            continue
        rows = model._base_manager.filter(**{lookup: parent})
        if rows.exists():
            left.append(rows)
            for wall in walls:
                if names := _named_alike(wall, type(parent), model):
                    if wall.pk not in naming:
                        naming[wall.pk] = _wall_to_name_more(wall, parent)
                    naming[wall.pk].permissions.add(*names)
                    naming[wall.pk].protect(rows)
    if isinstance(parent, Document):
        for label, (corpus, runs_on) in _RUNS.items():
            alone = {f"{corpus}__isnull": True, runs_on: parent}
            left.append(apps.get_model(label)._base_manager.filter(**alone))
    for wall in walls:
        wall.protect(*left)


def _wall_to_name_more(wall: Any, parent: Model) -> Any:
    """``wall`` if ``parent`` is all that it protects, or else a copy of it.

    It may protect other matters, and must not take more from those.
    """
    this = {"content_type": get_content_type(parent), "object_pk": str(parent.pk)}
    if not wall.protected_objects.exclude(**this).exists():
        return wall
    copy = Wall.objects.create(
        name=f"{wall.name[:200]} ({parent._meta.verbose_name} {parent.pk})",
        kind=wall.kind,
        reason=wall.reason,
        reference=wall.reference,
        is_active=wall.is_active,
        starts_at=wall.starts_at,
        expires_at=wall.expires_at,
        created_by=wall.created_by,
    )
    parties = wall.parties.select_related("user", "group")
    copy.add_parties(*(party.user or party.group for party in parties))
    return copy


def _named_alike(wall: Any, parent: type[Model], child: type[Model]) -> Any:
    """What ``wall`` has to name besides to go on taking from ``child`` what it took.

    A wall that is limited to ``read_corpus`` hid the conversations about the corpus,
    because reading one takes that. Now it has to name ``read_conversation``.
    """
    asked = _ASKED_OF_THE_MATTER.get(child._meta.label, (P.READ,))
    alike = {
        f"{VERBS[action]}_{parent._meta.model_name}": (
            f"{VERBS[action]}_{child._meta.model_name}"
        )
        for action in asked
    }
    named = wall.permissions.filter(
        content_type=get_content_type(parent), codename__in=alike
    )
    names = [alike[codename] for codename in named.values_list("codename", flat=True)]
    own = Permission.objects.filter(content_type=get_content_type(child))
    return list(
        own.filter(codename__in=names).exclude(pk__in=wall.permissions.values("pk"))
    )


def _walls_around(rows: Iterable[Model]) -> list[Any]:
    """The walls that name one of ``rows`` of any models, in force or not."""
    named = Q(pk__in=[])
    for row in rows:
        named |= Q(
            protected_objects__content_type=get_content_type(row),
            protected_objects__object_pk=str(row.pk),
        )
    return list(Wall.objects.filter(named).distinct())


def pass_on_walls(sources: Iterable[Model], target: Model) -> None:
    """Put the walls around ``sources`` around ``target``, which takes their place."""
    for wall in _walls_around(sources):
        wall.protect(target)


def copy_walls(model: type[Model], copies: Mapping[Any, Any]) -> None:
    """Put the walls around rows of ``model`` around their copies as well.

    ``copies`` has the ID of each copy by that of its original, which may be deleted by
    now. A wall that forbids no reading, such as a legal hold, stays where it is: what has
    to be kept is the original.
    """
    by_key = {str(original): copy for original, copy in copies.items()}
    behind: defaultdict[Any, set[Any]] = defaultdict(set)
    for each in WallObject.objects.filter(
        content_type=get_content_type(model), object_pk__in=by_key
    ).select_related("wall"):
        behind[each.wall].add(by_key[each.object_pk])
    for wall, pks in behind.items():
        named = wall.permissions.values_list("codename", flat=True)
        # One around a corpus can name READ of what is in it, such as its documents.
        if not named or any(name.startswith(f"{VERBS[P.READ]}_") for name in named):
            wall.protect(model._base_manager.filter(pk__in=pks))

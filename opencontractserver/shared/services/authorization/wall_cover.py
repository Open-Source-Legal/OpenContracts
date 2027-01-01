"""What a wall covers besides the rows that it names, and where it goes along.

A wall around a corpus covers what is in it and what people made about it
(:func:`register_cascades`). It outlives the corpus (:func:`hand_down`), and goes around
new versions (:func:`pass_on_walls`) and copies (:func:`copy_walls`).

How the rules ask about walls is in ``ethical_walls.py``.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from functools import lru_cache
from types import MappingProxyType
from typing import Any

from django.apps import apps
from django.contrib.auth.models import Permission
from django.db.models import SET_NULL, Model, Q
from walls import barriers
from walls.ctypes import get_content_type
from walls.models import Wall, WallObject

from opencontractserver.conversations.models import Conversation
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.types.enums import PermissionTypes as P

from .actions import VERBS
from .policies import policy_for

_MATTERS = (Corpus, Document, Conversation)
# Models whose rows keep rights of their own (their creator, grants, a public flag) though
# they are about a matter.
_ABOUT_A_MATTER = (
    "agents.AgentActionResult",
    "analyzer.Analysis",
    "annotations.LabelSet",
    "annotations.Note",
    "badges.Badge",
    "conversations.ChatMessage",
    "conversations.Conversation",
    "corpuses.Artifact",
    "corpuses.CorpusAction",
    "corpuses.CorpusActionExecution",
    "documents.DocumentAnalysisRow",
    "extracts.Column",
    "extracts.Datacell",
    "extracts.Extract",
    "extracts.Fieldset",
    "feedback.UserFeedback",
)
# The fields that lead there, where they are not the ``parents`` of its policy: its rule
# asks about the others by itself, or does not ask about one of these.
_LEAD_THERE = {
    "agents.AgentActionResult": ("corpus_action",),
    "corpuses.CorpusActionExecution": ("corpus", "document"),
    "documents.DocumentAnalysisRow": ("document",),
}


@lru_cache(maxsize=None)
def matters_of(label: str) -> Mapping[str, str]:
    """What a row of this model is about, and the lookup from the row to it.

    That is each of its parents (``Policy.parents``) that is a corpus, a document or a
    conversation, and where a parent is none of these, such parents of that one.
    """

    def matters(model: Any, fields: Iterable[str]) -> Iterator[tuple[str, type[Model]]]:
        for field in fields:
            yield field, model._meta.get_field(field).related_model

    def lookups() -> Iterator[tuple[str, type[Model]]]:
        fields = _LEAD_THERE.get(label) or policy_for(model).parents
        for field, parent in matters(model, fields):
            if parent in _MATTERS:
                yield field, parent
                continue
            for further, above in matters(parent, policy_for(parent).parents):
                if above in _MATTERS:
                    yield f"{field}__{further}", above

    model = apps.get_model(label)
    found: dict[str, str] = {}
    for lookup, matter in lookups():
        name = str(matter._meta.model_name)
        if name in found:
            raise ValueError(f"{label} is about more than one {name}")
        found[name] = lookup
    return MappingProxyType(found)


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
    matters = {str(matter._meta.model_name): matter for matter in _MATTERS}
    for label in _ABOUT_A_MATTER:
        for name, lookup in matters_of(label).items():
            barriers.register_cascade(apps.get_model(label), matters[name], via=lookup)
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
    for label in _ABOUT_A_MATTER:
        model = apps.get_model(label)
        lookup = matters_of(label).get(parent._meta.model_name or "", "")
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

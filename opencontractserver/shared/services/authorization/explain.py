"""Say why someone may or may not do something, in words an administrator can use.

The answer is always the one ``user_can`` gives. The reasons are looked up again
for people to read, so nothing may be decided with them.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from importlib import import_module
from pkgutil import iter_modules
from typing import Any

from django.db.models import Exists, Model, OuterRef
from django.utils.module_loading import module_has_submodule
from walls import barriers

import opencontractserver
from opencontractserver.conversations.models import ChatMessage, Conversation
from opencontractserver.corpuses.models import Corpus, CorpusAction, CorpusFolder
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.shared.grant_cache import grant_table
from opencontractserver.shared.refusals import only_asking
from opencontractserver.shared.user_can_mixin import (
    is_deactivated,
    resolve_user_for_user_can,
)
from opencontractserver.types.enums import PermissionTypes as P

from .actions import ALL, CRUD, VERBS, components
from .annotations import creation_paths
from .corpus_actions import can_manage, can_start
from .corpuses import (
    can_change_memory,
    can_open,
    can_read_memory,
    can_replace_document,
    can_view_moderators,
    covered_paths,
    document_record_error,
)
from .deletion import reaching_a_hold
from .discussions import can_edit_message, can_moderate, can_remove, postable
from .imports import import_destinations
from .labels import can_extend_labels
from .other_rules import SERVICE_RULES, OtherRule
from .policies import can, policy_for
from .standard import is_shown_by_public_corpus, rows_by_own_rights


@dataclass(frozen=True)
class Explanation:
    """One answer, the rule behind it, and the answers it was made of."""

    allowed: bool
    question: str
    rule: str
    reasons: tuple[str, ...] = ()
    parents: tuple[tuple[str, Explanation], ...] = ()
    besides: tuple[str, ...] = ()

    def lines(self, label: str = "", depth: int = 0) -> list[str]:
        pad = "  " * depth
        answer = "yes" if self.allowed else "no"
        prefix = f"{label}: " if label else ""
        found = [f"{pad}{prefix}{self.question} {answer}"]
        found.append(f"{pad}  rule: {self.rule}")
        found += [f"{pad}  {reason}" for reason in self.reasons]
        for name, parent in self.parents:
            found += parent.lines(name, depth + 1)
        return found + [f"{pad}  besides: {other}" for other in self.besides]

    def __str__(self) -> str:
        return "\n".join(self.lines())


def _replaces(user, document) -> bool:
    """In one of its corpuses. That takes UPDATE there as well."""
    paths = DocumentPath.objects.live(document=document).select_related("corpus")
    return any(
        can(user, path.corpus, P.UPDATE)
        and can_replace_document(user, path, attempt=False)
        for path in paths
    )


def _keeps_records(user, document) -> bool:
    """In one of its corpuses. That is its metadata and its summary."""
    paths = DocumentPath.objects.live(document=document)
    return any(
        not document_record_error(user, path.corpus_id, document.pk, P.UPDATE)
        for path in paths
    )


def _annotates(user, document) -> bool:
    """In one of its corpuses."""
    paths = DocumentPath.objects.live(document=document)
    return any(
        creation_paths(user, path.corpus_id).filter(document=document).exists()
        for path in paths
    )


def _reads_memory(user, corpus) -> bool:
    return can(user, corpus, P.READ) and can_read_memory(user, corpus)


def _extends(user, corpus) -> bool:
    return can(user, corpus, P.UPDATE) and can_extend_labels(
        user, corpus, attempt=False
    )


def _starts(user, action) -> bool:
    return not action.disabled and can_start(user, action)


def _imports(user, corpus) -> bool:
    return import_destinations(user).filter(pk=corpus.pk).exists()


def _imports_annotated(user, corpus) -> bool:
    corpuses = import_destinations(user, annotated=True)
    return corpuses.filter(pk=corpus.pk).exists()


def _writes_in(user, thread) -> bool:
    return postable(Conversation.objects.filter(pk=thread.pk), user).exists()


# The rules in this package, by model.
OTHER_RULES: dict[type[Model], tuple[OtherRule, ...]] = {
    Document: (
        OtherRule("annotate it", "annotations.py::creation_paths", _annotates),
        OtherRule(
            "open it, by itself or in a corpus", "corpuses.py::can_open", can_open
        ),
        OtherRule("replace it", "corpuses.py::can_replace_document", _replaces),
        OtherRule(
            "change its metadata and its summary in a corpus",
            "corpuses.py::document_record_error",
            _keeps_records,
        ),
    ),
    Corpus: (
        OtherRule("run its actions", "corpus_actions.py::can_manage", can_manage),
        OtherRule("read its memory", "corpuses.py::can_read_memory", _reads_memory),
        OtherRule(
            "change its memory", "corpuses.py::can_change_memory", can_change_memory
        ),
        OtherRule(
            "see its moderators",
            "corpuses.py::can_view_moderators",
            can_view_moderators,
        ),
        OtherRule(
            "add labels to its label set", "labels.py::can_extend_labels", _extends
        ),
        OtherRule("upload to it", "imports.py::import_destinations", _imports),
        OtherRule(
            "upload to it with annotations",
            "imports.py::import_destinations",
            _imports_annotated,
        ),
    ),
    CorpusAction: (OtherRule("start it", "corpus_actions.py::can_start", _starts),),
    Conversation: (
        OtherRule("write in it", "discussions.py::postable", _writes_in),
        OtherRule(
            "moderate it",
            "discussions.py::can_moderate",
            lambda user, thread: can_moderate(thread, user),
        ),
        OtherRule("delete it", "discussions.py::can_remove", can_remove),
    ),
    ChatMessage: (
        OtherRule("edit it", "discussions.py::can_edit_message", can_edit_message),
        OtherRule("delete it", "discussions.py::can_remove", can_remove),
    ),
}
# For a row of most models, if the question is about deleting it. A wall around a record of
# something that has to stay keeps what that hangs on. The services that delete these three
# ask about more, and say so themselves.
DELETED_BY_A_SERVICE = (Corpus, CorpusFolder, Document)
DELETED_ALONG = OtherRule(
    "delete what goes along with it",
    "deletion.py::reaching_a_hold",
    lambda user, row: reaching_a_hold(user, [row]) is None,
)


def load_service_rules() -> None:
    """Import every app service. A command does not do that by itself."""
    for app in iter_modules(opencontractserver.__path__, "opencontractserver."):
        if app.name == "opencontractserver.tests" or not app.ispkg:
            continue
        for name in ("services", "document_service"):
            if module_has_submodule(import_module(app.name), name):
                module = import_module(f"{app.name}.{name}")
                # A single module in some apps.
                for found in iter_modules(getattr(module, "__path__", ())):
                    import_module(f"{module.__name__}.{found.name}")


def _besides(user, row, action) -> list[str]:
    """What the rules outside the policy table say about ``user``. They answer whichever
    action was asked about, except for ``DELETED_ALONG``."""
    if row.pk is None:
        return []
    load_service_rules()
    of_services = SERVICE_RULES.get(row._meta.label, {})
    rules = [*OTHER_RULES.get(type(row), ()), *of_services.values()]
    if P.DELETE in components(action) and type(row) not in DELETED_BY_A_SERVICE:
        rules.append(DELETED_ALONG)
    with only_asking():
        return [
            f"{'may' if rule.holds(user, row) else 'may not'} {rule.what} "
            f"({rule.decided_by})"
            for rule in sorted(rules, key=lambda rule: rule.what)
        ]


def _needed(action):
    if action == P.ALL:
        return ALL
    if action == P.CRUD:
        return CRUD
    return {P.UPDATE if action == P.EDIT else action}


def _walls(user, row, action) -> list[str]:
    """The walls in the way. Only for administrators: a wall is itself a secret."""
    names = {
        wall.name
        for needed in {*_needed(action), P.READ}
        if needed in VERBS
        for wall in barriers.walls_between(
            user, row, f"{VERBS[needed]}_{row._meta.model_name}"
        )
    }
    return sorted(names)


def _grants(user, row) -> dict[str, set[P]]:
    """What ``user`` was granted on ``row`` itself, by how they got it."""
    found: dict[str, set[P]] = {}
    by_codename = {f"{verb}_{row._meta.model_name}": a for a, verb in VERBS.items()}
    for groups in (False, True):
        table = grant_table(type(row), groups=groups)
        if table is None:
            continue
        holder = {"group__in": user.groups.all()} if groups else {"user": user}
        rows = table.objects.filter(content_object=row, **holder)
        fields = (
            ("group__name", "permission__codename")
            if groups
            else (
                "user__pk",
                "permission__codename",
            )
        )
        for name, codename in rows.values_list(*fields):
            if codename in by_codename:
                source = f'the group "{name}"' if groups else "a direct grant"
                found.setdefault(source, set()).add(by_codename[codename])
    return found


def _own_rights(user, row, action) -> tuple[list[str], bool]:
    """What the row itself says about ``user``, and whether that is all it takes.

    Facts only. Some rules want more than these, or do not count one of them.
    """
    reasons = []
    needed = set(_needed(action))
    if getattr(row, "is_public", False):
        reasons.append("it is public")
        needed.discard(P.READ)
    elif is_shown_by_public_corpus(user, row):
        reasons.append("a public corpus shows it")
        needed.discard(P.READ)
    if user.is_authenticated:
        if getattr(row, "creator_id", None) == user.pk:
            return [*reasons, "the user created it"], True
        for source, held in sorted(_grants(user, row).items()):
            names = ", ".join(sorted(action.value for action in held))
            reasons.append(f"{source} gives {names}")
            needed -= held
    if needed:
        names = ", ".join(sorted(action.value for action in needed))
        reasons.append(f"nothing on the row itself gives {names}")
    return reasons, not needed


def _shown_by_corpuses(user, document) -> list[str]:
    """Corpuses that open ``document`` to ``user``, although READ on it is refused."""
    corpuses = (
        rows_by_own_rights(Corpus, user)
        .filter(Exists(covered_paths(user, OuterRef("pk")).filter(document=document)))
        .order_by("pk")
    )
    return [
        f"corpus {pk} shows it anyway, to whoever can read that corpus"
        for pk in corpuses.values_list("pk", flat=True)
    ]


def explain_access(user: Any, row: Any, action: P) -> Explanation:
    """Whether ``user`` may do ``action`` to ``row``, and which rule says so.

    ``besides`` has what they may do to it by a rule of its own.
    """
    actor = resolve_user_for_user_can(user)
    answer = _explain(user, row, action)
    if actor is None or is_deactivated(actor):
        return answer
    return replace(answer, besides=tuple(_besides(actor, row, action)))


def _explain(user, row, action) -> Explanation:
    """``explain_access`` for a row or one of its parents."""
    policy = policy_for(type(row))
    actor = resolve_user_for_user_can(user)
    who = "nobody" if actor is None else actor.get_username() or "a visitor"
    question = f"may {who} {action.value} {row._meta.label} {row.pk}?"
    if actor is None:
        return Explanation(False, question, policy.rule, ("no such account",))
    if is_deactivated(actor):
        reason = "the account is deactivated"
        return Explanation(False, question, policy.rule, (reason,))

    allowed = can(actor, row, action)
    walls = [f'the wall "{name}" is in the way' for name in _walls(actor, row, action)]
    reasons, enough = (
        _own_rights(actor, row, action) if policy.own_rights else ([], True)
    )
    parents = [
        (name, _explain(actor, parent, action))
        for name in policy.parents
        if (parent := getattr(row, name, None)) is not None
    ]
    if allowed and not enough:
        reasons.append("the rule opens it all the same")
    elif not allowed and enough and not walls and all(p.allowed for _, p in parents):
        reasons.append("the rule asks for more than this")
    if action != P.READ and not allowed and not can(actor, row, P.READ):
        reasons.append("nobody changes what they cannot read, and READ is refused")
    if action == P.READ and not allowed and isinstance(row, Document):
        reasons += _shown_by_corpuses(actor, row)
    reasons = walls + reasons
    return Explanation(allowed, question, policy.rule, tuple(reasons), tuple(parents))

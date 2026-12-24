"""Which rule decides for each model. Every list and every check starts here.

``visible`` is behind every ``visible_to_user`` and ``can`` behind every
``user_can``, so the two cannot follow different rules. A model without an entry
in ``POLICIES`` follows ``standard``: its creator, a grant, or the public flag
for READ. The others show or belong to something else, which then has a say.

An ethical wall overrides all of them (see ``ethical_walls``).
"""

from collections.abc import Callable
from typing import Any, NamedTuple

from django.contrib.auth.models import AnonymousUser

from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.shared.user_can_mixin import resolve_user_for_user_can
from opencontractserver.types.enums import PermissionTypes as P

from . import annotations, discovery, discussions, labels, links, sources
from .standard import can_access, readable, readable_tree


class Policy(NamedTuple):
    """How access to one model is decided."""

    # For people: shown by ``explain``.
    rule: str
    # (rows, user) -> the rows the user may read.
    rows: Callable[..., Any]
    # (user, row, action, **options) -> whether the user may do it.
    can: Callable[..., bool]
    # Fields that lead to what the row belongs to, for explanations.
    parents: tuple[str, ...] = ()
    # Whether creator, public flag and grants of the row itself count.
    own_rights: bool = False


def _standard_rows(rows, user):
    return rows.filter(readable(rows.model, user)).distinct()


def _is_listed(user, row) -> bool:
    rows = without_tree_walk(type(row)._default_manager.all())
    return visible(rows.filter(pk=row.pk), user).exists()


def _listed_or(change):
    """READ is whatever the list shows. ``change`` decides on all other actions."""

    def can(user, row, action, **options):
        if action == P.READ:
            return _is_listed(user, row)
        return change(user, row, action, **options)

    return can


def _nobody(user, row, action, **options):
    return False


def _whoever_reads_it(user, row, action, **options):
    return _is_listed(user, row)


def _corpus_decides(user, row, action, **options):
    return row.corpus.user_can(user, action, **options)


def _agent_change(user, agent, action, **options):
    """An agent answers for its corpus, so changing it takes CRUD there.

    A global agent has no corpus. It takes the right on the agent itself.
    """
    if agent.corpus is not None:
        return agent.corpus.user_can(user, P.CRUD, **options)
    return can_access(user, agent, action, **options)


def _signed_in(rows, user):
    return rows if user.is_authenticated else rows.none()


def _in_readable_corpus(rows, user, corpus="corpus"):
    return sources.source_details(_standard_rows(rows, user), user, corpus)


STANDARD = Policy(
    "The creator, a grant to the user or one of their groups, or, for READ, the "
    "public flag. A public corpus also shows the labels of its label set.",
    _standard_rows,
    can_access,
    own_rights=True,
)

_INHERITED = "Takes its rights from its document and its corpus, both of them."

POLICIES: dict[str, Policy] = {
    "agents.agentactionresult": Policy(
        "Read by whoever can read the corpus and what the run was about.",
        discovery.agent_results,
        _listed_or(can_access),
        parents=("corpus_action", "document", "triggering_conversation"),
    ),
    "agents.agentconfiguration": Policy(
        "Active agents only. A global agent is for everyone, a corpus agent for "
        "whoever can read the corpus. Changing it takes CRUD on that corpus.",
        discovery.active_agents,
        _listed_or(_agent_change),
        parents=("corpus",),
        own_rights=True,
    ),
    "analyzer.analysis": Policy(
        "Its own rights, and READ also needs its corpus.",
        lambda rows, user: _in_readable_corpus(rows, user, "analyzed_corpus"),
        _listed_or(can_access),
        parents=("analyzed_corpus",),
        own_rights=True,
    ),
    "annotations.annotation": Policy(
        f"{_INHERITED} Corpus READ is enough to read it. One made by a private "
        "analysis or extract also needs access to that. Structure is read-only.",
        annotations.browse_annotations,
        _listed_or(annotations.can_change_row),
        parents=("document", "corpus", "created_by_analysis", "created_by_extract"),
    ),
    "annotations.corpusreference": Policy(
        "Needs READ on the corpus and on both documents themselves. Written by "
        "the enrichment, never by hand.",
        links.citations,
        _listed_or(_nobody),
        parents=("corpus", "source_annotation", "target_document", "target_corpus"),
    ),
    "annotations.labelset": Policy(
        "Its own rights. One that was made for a corpus, and is in use there, also "
        "follows that corpus for READ and UPDATE. A public corpus shows its label "
        "set to everyone.",
        lambda rows, user: rows.filter(labels.label_sets(user, P.READ)).distinct(),
        labels.can_access_label_set,
        parents=("corpus",),
        own_rights=True,
    ),
    "annotations.note": Policy(
        f"{_INHERITED} Its author keeps every right to it. Grants on the note "
        "itself do not count.",
        lambda rows, user: rows.filter(annotations.readable_notes(user)).distinct(),
        annotations.can_access_note,
        parents=("document", "corpus"),
        own_rights=True,
    ),
    "annotations.relationship": Policy(
        f"{_INHERITED} One made by a private analysis or extract also needs "
        "access to that. Structure is read-only.",
        annotations.browse_relationships,
        _listed_or(annotations.can_change_row),
        parents=("document", "corpus", "created_by_analysis", "created_by_extract"),
    ),
    "conversations.chatmessage": Policy(
        "Read by whoever can read the conversation, its author, and by grant. Its "
        "public flag does not count, and a deleted one is closed to everyone.",
        discussions.messages,
        _listed_or(can_access),
        parents=("conversation",),
        own_rights=True,
    ),
    "conversations.conversation": Policy(
        "A chat is private to its creator and grants. A thread is also open to "
        "whoever can read the corpus and the document it is about. The public flag "
        "opens a chat only to people who are signed in. A deleted one is closed to "
        "everyone.",
        discussions.conversations,
        _listed_or(can_access),
        parents=("chat_with_corpus", "chat_with_document"),
        own_rights=True,
    ),
    # The corpus directory survives a failing grant lookup: it then shows less.
    "corpuses.corpus": STANDARD._replace(
        rows=lambda rows, user: rows.filter(readable_tree(rows.model, user)).distinct()
    ),
    "corpuses.corpusaction": Policy(
        "Its own rights, and READ also needs the corpus.",
        _in_readable_corpus,
        _listed_or(can_access),
        parents=("corpus",),
        own_rights=True,
    ),
    "corpuses.corpusactiontemplate": Policy(
        "A catalog for everyone who is signed in. Changed in the admin site.",
        _signed_in,
        _listed_or(_nobody),
    ),
    "corpuses.corpusfolder": Policy(
        "The corpus decides. A folder has no rights of its own.",
        discovery.corpus_folders,
        _corpus_decides,
        parents=("corpus",),
    ),
    "documents.documentanalysisrow": Policy(
        "READ needs its document and the analysis or extract it came from.",
        sources.analysis_rows,
        _listed_or(can_access),
        parents=("document", "analysis", "extract"),
    ),
    "documents.documentrelationship": Policy(
        "Takes its rights from both documents and the corpus, all of them.",
        links.document_links,
        links.can_access_document_link,
        parents=("source_document", "target_document", "corpus"),
    ),
    "extracts.datacell": Policy(
        "Its own rights, and READ also needs its document and its extract or "
        "metadata schema.",
        sources.datacell_details,
        _listed_or(can_access),
        parents=("document", "extract"),
        own_rights=True,
    ),
    "extracts.extract": Policy(
        "Its own rights, and READ also needs its corpus. Never for visitors.",
        lambda rows, user: _signed_in(_in_readable_corpus(rows, user), user),
        _listed_or(can_access),
        parents=("corpus",),
        own_rights=True,
    ),
    "feedback.userfeedback": Policy(
        "Its own rights, and whoever can read the annotation can read it.",
        lambda rows, user: rows.filter(
            annotations.readable_feedback(rows.model, user)
        ).distinct(),
        _listed_or(can_access),
        parents=("commented_annotation",),
        own_rights=True,
    ),
    "research.researchreport": Policy(
        "Its creator alone, for as long as they can read everything it quotes.",
        discovery.personal_reports,
        _whoever_reads_it,
        parents=("corpus",),
    ),
    "users.user": Policy(
        "Active accounts: one's own, and public profiles.",
        discovery.visible_accounts,
        _listed_or(_nobody),
    ),
}


def policy_for(model) -> Policy:
    """The policy of a model. A model nobody wrote a rule for has none."""
    model = model._meta.concrete_model or model
    policy = POLICIES.get(model._meta.label_lower)
    if policy is not None:
        return policy
    if not hasattr(model._default_manager, "visible_to_user"):
        raise TypeError(f"{model._meta.label} has no access rule.")
    return STANDARD


def visible(rows, user):
    """The ``rows`` that ``user`` may read. An unknown user is a visitor."""
    actor = resolve_user_for_user_can(user)
    if actor is None:
        actor = AnonymousUser()
    return policy_for(rows.model).rows(rows, actor)


def can(user, row, action, *, include_group_permissions=True, request=None) -> bool:
    """Whether ``user`` may do ``action`` to ``row``. An unknown user may do nothing."""
    actor = resolve_user_for_user_can(user)
    if actor is None:
        return False
    return policy_for(type(row)).can(
        actor,
        row,
        action,
        include_group_permissions=include_group_permissions,
        request=request,
    )

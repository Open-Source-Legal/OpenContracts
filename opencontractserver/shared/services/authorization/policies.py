"""Which rule decides for each model. Every list and every check starts here.

``visible`` is behind every ``visible_to_user`` and ``can`` behind every
``user_can``, so the two cannot follow different rules. ``allowed`` and ``rights``
are ``can`` for many rows at once. Every model has its entry
in ``POLICIES``, and one without is refused. Those listed as ``STANDARD`` follow
``standard``: their creator, a grant, or the public flag for READ. The others show
or belong to something else, which then has a say.

An ethical wall overrides all of them (see ``ethical_walls``).

A rule returns every row once: it looks other tables up with subqueries and never
joins a relation to many rows. So it needs no ``distinct()``, which would sort all
rows that the user can read before the first page.
"""

from collections.abc import Callable, Iterable
from typing import Any, NamedTuple

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.db.models import Prefetch, prefetch_related_objects

from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.shared.grant_cache import grant_table, load_grants
from opencontractserver.shared.request_memo import deciding
from opencontractserver.shared.user_can_mixin import (
    is_deactivated,
    resolve_user_for_user_can,
)
from opencontractserver.types.enums import PermissionTypes as P

from . import (
    annotation_rights,
    annotations,
    corpus_actions,
    corpuses,
    discovery,
    discussions,
    labels,
    links,
    notes,
    sources,
)
from .actions import INHERITED, VERBS, components
from .ethical_walls import look_up_walls, walled
from .roles import is_authority_admin, is_creator, owned_rows, site_admin
from .standard import authorized, can_access, readable


class Policy(NamedTuple):
    """How access to one model is decided."""

    # For people: shown by ``explain``.
    rule: str
    # (rows, user) -> the rows the user may read.
    rows: Callable[..., Any]
    # (user, row, action) -> whether the user may do it. Any other action
    # than READ also takes READ. ``can`` below asks for that.
    can: Callable[..., bool]
    # Fields that lead to what the row belongs to, for explanations.
    parents: tuple[str, ...] = ()
    # Whether creator, public flag and grants of the row itself count.
    own_rights: bool = False
    # Whether a grant on the row itself gives anything. See ``takes_grants``.
    grants: bool = True


def _standard_rows(rows, user):
    return rows.filter(readable(rows.model, user))


def _is_listed(user, row) -> bool:
    rows = without_tree_walk(type(row)._default_manager.all())
    return visible(rows.filter(pk=row.pk), user).exists()


def _listed_or(change):
    """READ is whatever the list shows. ``change`` decides on all other actions."""

    def can(user, row, action):
        if action == P.READ:
            return _is_listed(user, row)
        return change(user, row, action)

    return can


# READ is whatever the list shows. The row's own rights decide on the rest.
_by_own_rights = _listed_or(can_access)
# So do they on a conversation, but having started it counts less.
_as_its_creator_or_shared = _listed_or(discussions.can_change)
# The document and the corpus of the row decide on the rest.
_by_both_parents = _listed_or(annotation_rights.can_change_row)


def _nobody(user, row, action):
    return False


def _whoever_reads_it(user, row, action):
    return True


def _corpus_decides(user, row, action):
    return row.corpus.user_can(user, action)


def _agent_change(user, agent, action):
    """An agent answers for its corpus, so changing it takes CRUD there.

    A global agent has no corpus and works for everyone, so it is administered. Having
    made it gives no right to it, or a former administrator would keep it.
    """
    if agent.corpus is not None:
        return agent.corpus.user_can(user, P.CRUD)
    return site_admin(user) and not walled(user, agent, action)


def _poster_change(user, poster, action):
    return is_creator(user, poster) or site_admin(user)


def _badge_change(user, badge, action):
    """UPDATE on its corpus is enough for anything. Global ones are administered."""
    if badge.corpus is not None:
        return badge.corpus.user_can(user, P.UPDATE)
    return site_admin(user)


def _appointment(user, moderator, action):
    corpora = type(moderator.corpus).objects.filter(pk=moderator.corpus_id)
    return owned_rows(corpora, user, P.PERMISSION).exists()


def _administered(user, row, action):
    return site_admin(user)


def _authority_registry(rows, user):
    return rows if is_authority_admin(user) else rows.none()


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
    **dict.fromkeys(
        (
            "analyzer.analyzer",
            "analyzer.gremlinengine",
            "annotations.annotationlabel",
            # Numbers and parser output. No API shows either of them by itself.
            "annotations.embedding",
            "annotations.structuralannotationset",
            # A vote is its voter's own. Everyone else sees the count only.
            "conversations.conversationvote",
            "conversations.messagevote",
            "corpuses.corpus",
            "corpuses.corpusgroup",
            "corpuses.corpusvote",
            "documents.document",
            "documents.ingestionsource",
            "users.userexport",
            "users.userimport",
        ),
        STANDARD,
    ),
    "agents.agentactionresult": Policy(
        "Read by whoever can read the corpus and what the run was about.",
        discovery.agent_results,
        _by_own_rights,
        parents=("corpus_action", "document", "triggering_conversation"),
    ),
    "agents.agentconfiguration": Policy(
        "A global agent is for everyone, a corpus agent for whoever can read the "
        "corpus. Changing it takes CRUD on that corpus, or a superuser if it has none. "
        "While it is switched off, only those who may change it see it.",
        discovery.agents_shown,
        _listed_or(_agent_change),
        parents=("corpus",),
        own_rights=True,
        grants=False,
    ),
    "analyzer.analysis": Policy(
        "Its own rights, and READ also needs its corpus.",
        lambda rows, user: _in_readable_corpus(rows, user, "analyzed_corpus"),
        _by_own_rights,
        parents=("analyzed_corpus",),
        own_rights=True,
    ),
    "annotations.annotation": Policy(
        f"{_INHERITED} Corpus READ is enough to read it. One made by a private "
        "analysis or extract also needs access to that. Structure is read-only.",
        annotations.browse_annotations,
        _by_both_parents,
        parents=("document", "corpus", "created_by_analysis", "created_by_extract"),
        grants=False,
    ),
    "annotations.corpusreference": Policy(
        "Needs READ on the corpus and on both documents themselves. Written by "
        "the enrichment, never by hand.",
        links.citations,
        _listed_or(_nobody),
        parents=("corpus", "source_annotation", "target_document", "target_corpus"),
        grants=False,
    ),
    "annotations.labelset": Policy(
        "Its own rights. One that was made for a corpus, and is in use there, also "
        "follows that corpus for READ and UPDATE. A public corpus shows its label "
        "set to everyone.",
        lambda rows, user: rows.filter(labels.label_sets(user, P.READ)),
        labels.can_access_label_set,
        parents=("corpus",),
        own_rights=True,
    ),
    "annotations.note": Policy(
        f"{_INHERITED} Its author keeps every right to it. Grants on the note "
        "itself do not count.",
        lambda rows, user: rows.filter(notes.readable_notes(user)),
        notes.can_access_note,
        parents=("document", "corpus"),
        own_rights=True,
        grants=False,
    ),
    "annotations.relationship": Policy(
        f"{_INHERITED} One made by a private analysis or extract also needs "
        "access to that. Structure is read-only.",
        annotations.browse,
        _by_both_parents,
        parents=("document", "corpus", "created_by_analysis", "created_by_extract"),
        grants=False,
    ),
    "annotations.noterevision": Policy(
        "Read with its note. Written once, when the note is saved.",
        notes.note_revisions,
        _listed_or(_nobody),
        parents=("note",),
        grants=False,
    ),
    **dict.fromkeys(
        (
            "annotations.authorityfrontier",
            "annotations.authoritykeyequivalence",
            "annotations.authoritynamespace",
        ),
        Policy(
            "Part of the registry of authorities: for authority administrators.",
            _authority_registry,
            _listed_or(_whoever_reads_it),
            grants=False,
        ),
    ),
    "badges.badge": Policy(
        "Its own rights, and READ also needs its corpus. Changing it takes UPDATE on "
        "that corpus, or a superuser if it has none.",
        _in_readable_corpus,
        _listed_or(_badge_change),
        parents=("corpus",),
        own_rights=True,
    ),
    "badges.userbadge": Policy(
        "Shown with the profile of the person. An award for a corpus, or of a badge "
        "of a corpus, also takes READ on that corpus. Awarded and revoked by whoever "
        "runs the badge.",
        discovery.awards,
        _listed_or(_nobody),
        parents=("user", "badge", "corpus"),
        grants=False,
    ),
    "conversations.chatmessage": Policy(
        "Read by whoever can read the conversation, its author, and by grant. Its "
        "public flag does not count, and a deleted one is closed to everyone.",
        discussions.messages,
        _by_own_rights,
        parents=("conversation",),
        own_rights=True,
    ),
    "conversations.conversation": Policy(
        "A chat is private to its creator and grants. A thread is for whoever can read "
        "the corpus and the document it is about, its creator included, and for those "
        "it was shared with. The public flag opens a chat only to people who are signed "
        "in. A deleted one is closed to everyone.",
        discussions.conversations,
        _as_its_creator_or_shared,
        parents=("chat_with_corpus", "chat_with_document"),
        own_rights=True,
    ),
    "conversations.corpusmoderator": Policy(
        "Read by the owner of the corpus and by the moderator. The owner appoints.",
        discussions.moderators,
        _listed_or(_appointment),
        parents=("corpus",),
        grants=False,
    ),
    "conversations.moderationaction": Policy(
        "Read by whoever moderates the conversation: its creator, the owner and the "
        "moderators of what a thread is about, and superusers. Never changed.",
        discussions.moderation_actions,
        _listed_or(_nobody),
        parents=("conversation",),
        grants=False,
    ),
    "conversations.userreputation": Policy(
        "Shown with the profile of the person. A score for a corpus also takes READ "
        "on that corpus. Computed, never changed by hand.",
        discovery.reputations,
        _listed_or(_nobody),
        parents=("corpus",),
        grants=False,
    ),
    "corpuses.artifact": Policy(
        "Read with its corpus, whatever its public flag says. Changed by whoever made "
        "it and by superusers, while they can read the corpus.",
        discovery.parts_of_a_corpus,
        _listed_or(_poster_change),
        parents=("corpus",),
        own_rights=True,
    ),
    "corpuses.corpusaction": Policy(
        "Its own rights, and READ also needs the corpus. UPDATE on the corpus is "
        "enough to read and delete it. If it runs on all corpuses, only a superuser "
        "can delete it.",
        corpus_actions.actions_shown,
        _listed_or(corpus_actions.can_change_action),
        parents=("corpus",),
        own_rights=True,
    ),
    "corpuses.corpusactionexecution": Policy(
        "Its own rights, and READ also needs the corpus.",
        _in_readable_corpus,
        _by_own_rights,
        parents=("corpus",),
        own_rights=True,
    ),
    "corpuses.corpusactiontemplate": Policy(
        "A catalog for everyone who is signed in. Changed in the admin site.",
        _signed_in,
        _listed_or(_nobody),
        grants=False,
    ),
    "corpuses.corpuscategory": Policy(
        "A catalog for everyone. Superusers manage it.",
        lambda rows, user: rows,
        _listed_or(_administered),
        grants=False,
    ),
    "corpuses.corpusfolder": Policy(
        "The corpus decides. A folder has no rights of its own.",
        discovery.parts_of_a_corpus,
        _corpus_decides,
        parents=("corpus",),
        grants=False,
    ),
    "documents.documentanalysisrow": Policy(
        "READ needs its document and the analysis or extract it came from.",
        sources.analysis_rows,
        _by_own_rights,
        parents=("document", "analysis", "extract"),
    ),
    "documents.documentpath": Policy(
        "Read with its corpus. Where a document was before also needs the document. "
        "The services that file documents ask for UPDATE on the corpus.",
        corpuses.filed_documents,
        _listed_or(_nobody),
        parents=("corpus", "document"),
        grants=False,
    ),
    "documents.documentrelationship": Policy(
        "Takes its rights from both documents and the corpus, all of them.",
        links.document_links,
        links.can_access_document_link,
        parents=("source_document", "target_document", "corpus"),
        grants=False,
    ),
    "documents.documentsummaryrevision": Policy(
        "Read with its document and its corpus, as the summary is. Written once, when "
        "the summary is saved.",
        lambda rows, user: rows.filter(annotations.readable_parents(user)),
        _listed_or(_nobody),
        parents=("document", "corpus"),
        grants=False,
    ),
    "extracts.column": Policy(
        "Read with its schema, or, for a metadata field, with the corpus. In an "
        "extraction schema its own rights open it as well. It changes with the schema "
        "or the corpus. Only its author deletes a column of an extraction schema.",
        sources.columns,
        _listed_or(sources.can_change_column),
        parents=("fieldset",),
        own_rights=True,
    ),
    "extracts.datacell": Policy(
        "Read with its extract and with READ on the document itself. A metadata value "
        "is read with the corpus. Changing it takes its own rights as well.",
        sources.datacell_details,
        _by_own_rights,
        parents=("document", "extract"),
        own_rights=True,
    ),
    "extracts.extract": Policy(
        "Its own rights, and READ also needs its corpus. Never for visitors.",
        lambda rows, user: _signed_in(_in_readable_corpus(rows, user), user),
        _by_own_rights,
        parents=("corpus",),
        own_rights=True,
    ),
    "extracts.fieldset": Policy(
        "Its own rights, and READ on a metadata schema also needs its corpus.",
        sources.fieldsets,
        _by_own_rights,
        parents=("corpus",),
        own_rights=True,
    ),
    "feedback.userfeedback": Policy(
        "Its own rights, and whoever can read the annotation can read it.",
        lambda rows, user: rows.filter(notes.readable_feedback(rows.model, user)),
        _by_own_rights,
        parents=("commented_annotation",),
        own_rights=True,
    ),
    "notifications.notification": Policy(
        "Its recipient alone.",
        discovery.for_recipient,
        _listed_or(_whoever_reads_it),
        parents=("recipient",),
        grants=False,
    ),
    "research.researchreport": Policy(
        "Its creator alone, for as long as they can read everything it quotes.",
        discovery.personal_reports,
        _listed_or(_whoever_reads_it),
        parents=("corpus",),
        grants=False,
    ),
    "users.assignment": Policy(
        "Both sides of the assignment, and superusers. No longer in use.",
        discovery.assignments,
        _listed_or(_nobody),
        parents=("assignor", "assignee"),
        grants=False,
    ),
    "users.user": Policy(
        "Active accounts: one's own, and public profiles.",
        discovery.visible_accounts,
        _listed_or(_nobody),
        grants=False,
    ),
}


_IMPORTS = "Bookkeeping of an import. Whoever imports sees a status, never the row."
_WORKERS = "worker_uploads/services: the token, the creator of the corpus, superusers."
_UPLOADS = "document_imports/services.py: whoever started the upload."
_INSTALLATION = "Says something about the installation, and about nobody's documents."
_MEMORY = "agents/services/corpus_memory_service.py: readers and editors of the corpus."
_PACKS = "enrichment/services/authority_pack_service.py: authority administrators."

# Models without a rule here, and who decides about them. ``visible_to_user`` and
# ``user_can`` refuse them. ``tests/architecture/test_policy_register.py`` fails for a model
# that is in neither list.
DECIDED_ELSEWHERE: dict[str, str] = {
    "agents.corpusmemoryrevision": _MEMORY,
    "agents.corpususermemory": f"{_MEMORY} A personal memory is for that person.",
    "annotations.annotationversiondecision": (
        "annotations/services/version_review.py: whoever may change the document and "
        "the corpus."
    ),
    "annotations.authoritypackactivation": _PACKS,
    "annotations.authoritypackartifact": _PACKS,
    "annotations.authorityrelationship": (
        "enrichment/services/governance_graph_service.py: shown between documents that "
        "the user can read."
    ),
    "corpuses.corpusengagementmetrics": "Shown with the corpus, as one of its fields.",
    "corpuses.temporaryfilehandle": "A file on its way to one task.",
    "document_imports.chunkeduploadpart": _UPLOADS,
    "document_imports.chunkeduploadsession": _UPLOADS,
    "documents.embeddingrepair": "Bookkeeping of a task. Nobody reads it.",
    "documents.pendingcorpusimport": _IMPORTS,
    "documents.pendingdocumentannotations": _IMPORTS,
    "documents.pipelinesettings": f"{_INSTALLATION} Superusers change it.",
    "users.auth0apitoken": "A credential of the installation. Nobody reads it.",
    "users.automationcredential": (
        "users/services/automation_credentials.py: its person, and superusers."
    ),
    "users.installation": _INSTALLATION,
    "users.systemstats": _INSTALLATION,
    "worker_uploads.corpusaccesstoken": _WORKERS,
    "worker_uploads.ingestionoperation": _WORKERS,
    "worker_uploads.ingestionreservation": _WORKERS,
    "worker_uploads.ingestionrun": _WORKERS,
    "worker_uploads.ingestionrunevent": _WORKERS,
    "worker_uploads.workeraccount": _WORKERS,
    "worker_uploads.workerauthoritysectionbatch": _WORKERS,
    "worker_uploads.workerdocumentupload": _WORKERS,
}


def policy_for(model) -> Policy:
    """The policy of a model. There is no default for one that nobody decided on."""
    model = model._meta.concrete_model or model
    label = model._meta.label_lower
    policy = POLICIES.get(label)
    if policy is None:
        elsewhere = DECIDED_ELSEWHERE.get(label)
        advice = (
            f"It is decided elsewhere. {elsewhere}"
            if elsewhere
            else "Add it to POLICIES in shared/services/authorization/policies.py."
        )
        raise TypeError(f"{model._meta.label} has no access rule. {advice}")
    return policy


def takes_grants(model) -> bool:
    """Whether a grant on a row of ``model`` gives anything.

    The rule must count grants, and the model needs the tables that hold them.
    """
    return policy_for(model).grants and grant_table(model) is not None


def published(rows: Iterable[Any]) -> set[Any]:
    """The IDs of those of ``rows``, of one model, that are published the legacy way.

    That is a grant to the configured default group.
    """
    rows = list(rows)
    if not rows or not takes_grants(type(rows[0])):
        return set()
    grants = grant_table(type(rows[0]), groups=True).objects.filter(
        content_object__in=[row.pk for row in rows],
        group__name=settings.DEFAULT_PERMISSIONS_GROUP,
    )
    return set(grants.values_list("content_object_id", flat=True))


def is_published(row) -> bool:
    return row.pk in published([row])


@deciding()
def visible(rows, user):
    """The ``rows`` that ``user`` may read. An unknown user is a visitor.

    A deactivated account reads nothing, not even what is public.
    """
    actor = resolve_user_for_user_can(user)
    if actor is None:
        actor = AnonymousUser()
    if is_deactivated(actor):
        return rows.none()
    return policy_for(rows.model).rows(rows, actor)


def can(user, row, action) -> bool:
    """Whether ``user`` may do ``action`` to ``row``.

    An unknown user may do nothing, and neither may a deactivated account.

    Nobody changes what they cannot read. A policy says who may change a row, and
    the row may have closed since, with its corpus or its document.
    """
    policy = policy_for(type(row))
    actor = resolve_user_for_user_can(user)
    if actor is None or is_deactivated(actor):
        return False
    wanted = [action]
    if action != P.READ and policy.can is not can_access:  # That one asks for READ.
        wanted.append(P.READ)
    with deciding():
        return all(policy.can(actor, row, needed) for needed in wanted)


@deciding()
def can_change(user, row, action) -> bool:
    """``can`` for any action but READ, on a row just found among the readable ones."""
    actor = resolve_user_for_user_can(user)
    if actor is None or is_deactivated(actor):
        return False
    return policy_for(type(row)).can(actor, row, action)


@deciding()
def allowed(rows, user, action):
    """The ``rows`` on which ``can`` allows ``action``, all of them at once."""
    policy = policy_for(rows.model)
    if action == P.READ:
        return visible(rows, user)
    actor = resolve_user_for_user_can(user)
    if actor is None or is_deactivated(actor):
        return rows.none()
    if policy.can in (can_access, _by_own_rights):
        # Own rights include READ. A list that asks for more has its say as well.
        listed = rows if policy.can is can_access else visible(rows, actor)
        for needed in components(action):
            listed = listed.filter(authorized(rows.model, actor, needed))
        return listed
    listed = list(visible(rows, actor))
    load_for_checks(listed, actor, [action])
    held = [row.pk for row in listed if policy.can(actor, row, action)]
    return rows.filter(pk__in=held)


@deciding()
def rights(rows: Iterable[Any], user) -> dict[Any, frozenset[P]]:
    """What ``user`` may do with each of ``rows``, loaded rows of one model, by ID.

    The answers are those of ``can``, and the number of queries does not grow with
    the rows. READ is asked again, because a surface may show a row for a reason of
    its own.
    """
    rows = list(rows)
    actor = resolve_user_for_user_can(user)
    held: dict[Any, frozenset[P]] = {row.pk: frozenset() for row in rows}
    if actor is None or is_deactivated(actor) or not rows:
        return held
    model = type(rows[0])
    policy = policy_for(model)
    stored = without_tree_walk(model._default_manager.filter(pk__in=held))
    listed = set(visible(stored, actor).values_list("pk", flat=True))
    shown = [row for row in rows if row.pk in listed]
    changes = [action for action in VERBS if action != P.READ]
    load_for_checks(shown, actor, changes)
    for row in shown:
        allowed_changes = (a for a in changes if policy.can(actor, row, a))
        held[row.pk] = frozenset((P.READ, *allowed_changes))
    return held


def load_for_flags(rows, user):
    """Load once what ``annotation_rights.row_rights`` would look up for each of ``rows``."""
    annotation_rights.remember_page(rows)
    with deciding():
        load_for_checks(rows, user, INHERITED)


def load_for_checks(rows, user, actions):
    """Load once what ``can`` would look up for each of ``rows`` of one model.

    That is the grants and the walls, and the same for what the rows belong to where
    the rule asks about it.
    """
    if not rows:
        return
    model = type(rows[0])
    policy = policy_for(model)
    if policy.grants or policy.own_rights:
        look_up_walls(user, rows, actions)
    if user.is_authenticated and takes_grants(model):
        load_grants(rows, user)
    if policy.can in (can_access, _by_own_rights, _as_its_creator_or_shared):
        return
    inherits = policy.can is _by_both_parents
    for field in policy.parents:
        wanted = actions
        if inherits and field in annotation_rights.PARENTS:
            # Whatever is asked of the row, its rule asks these for all of them.
            wanted = INHERITED
            loaded = annotation_rights.parents_for_request(rows, field)
        else:
            related = model._meta.get_field(field).related_model
            parents = without_tree_walk(related._base_manager.all())
            prefetch_related_objects(rows, Prefetch(field, queryset=parents))
            loaded = [getattr(row, field) for row in rows]
        load_for_checks([row for row in loaded if row is not None], user, wanted)

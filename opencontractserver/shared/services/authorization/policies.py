"""Which rule decides for each model. Every list and every check starts here.

``visible`` is behind every ``visible_to_user`` and ``can`` behind every
``user_can``, so the two cannot follow different rules. ``allowed`` and ``rights``
are ``can`` for many rows at once. Every model has its entry
in ``POLICIES``, and one without is refused. Those listed as ``STANDARD`` follow
``standard``: their creator, a grant, or the public flag for READ. The others show
or belong to something else, which then has a say.

An ethical wall overrides all of them (see ``ethical_walls``). The functions here ask
about the wall around the row itself, for every model and every action. A rule asks about
the walls around what the row belongs to.

A rule returns every row once: it looks other tables up with subqueries and never
joins a relation to many rows. So it needs no ``distinct()``, which would sort all
rows that the user can read before the first page.
"""

from collections import defaultdict
from collections.abc import Callable, Iterable
from typing import Any, NamedTuple

from django.conf import settings
from django.contrib.auth.models import AnonymousUser

from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.shared.grant_cache import (
    grant_table,
    load_grants,
    model_permission_grants,
)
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
from .actions import CRUD, VERBS
from .ethical_walls import applies, fence, look_up_walls, walled
from .roles import is_authority_admin
from .rules import (
    ADMINISTRATOR,
    AUTHOR,
    NOBODY,
    OWN_RIGHTS,
    WHOEVER_READS_IT,
    OwnerOf,
    Rule,
    Via,
    Without,
)
from .standard import by_own_rights, has_own_rights


class Policy(NamedTuple):
    """How access to one model is decided."""

    # For people: shown by ``explain``.
    rule: str
    # (rows, user) -> the rows the user may read.
    rows: Callable[..., Any]
    # Who may change a row, for any action but READ (``rules.py``). ``can`` and ``allowed``
    # ask for READ besides.
    change: Rule = NOBODY
    # Fields that lead to what the row belongs to. ``explain_access`` explains the rights
    # to them, and the audit trail looks for walls there. What a wall covers follows from
    # them as well (``wall_cover.py``).
    parents: tuple[str, ...] = ()
    # (user, row) -> READ on a loaded row, where that takes no look at the list.
    read: Callable[..., bool] | None = None
    # Whether creator, public flag and grants of the row itself count.
    own_rights: bool = False
    # Whether it is shown as a part of its document. Whoever is shown one reads it.
    inherits: bool = False


def _standard_rows(rows, user):
    return rows.filter(by_own_rights(rows.model, user))


def _is_listed(user, row) -> bool:
    rows = without_tree_walk(type(row)._default_manager.all())
    return visible(rows.filter(pk=row.pk), user).exists()


def _run_by_its_corpus(right: P) -> Rule:
    """Any change takes ``right`` on the corpus of the row.

    One without a corpus works for everyone, so it is administered. Having made it gives no
    right to it, or a former administrator would keep it.
    """
    return Via("corpus", right) | (Without("corpus") & ADMINISTRATOR)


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
    OWN_RIGHTS,
    read=lambda user, row: has_own_rights(user, row, P.READ),
    own_rights=True,
)

_INHERITED = "Takes its rights from its document and its corpus, both of them."
_ANNOTATION_RIGHTS: dict[str, Any] = {
    "change": annotation_rights.CHANGES,
    "inherits": True,
    "parents": ("document", "corpus", "created_by_analysis", "created_by_extract"),
}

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
        parents=("corpus_action", "document", "triggering_conversation"),
        change=OWN_RIGHTS,
    ),
    "agents.agentconfiguration": Policy(
        "A global agent is for everyone, a corpus agent for whoever can read the "
        "corpus. Changing it takes CRUD on that corpus, or a superuser if it has none. "
        "While it is switched off, only those who may change it see it.",
        discovery.agents_shown,
        change=_run_by_its_corpus(P.CRUD),
        parents=("corpus",),
        own_rights=True,
    ),
    "analyzer.analysis": Policy(
        "Its own rights, and READ also needs its corpus.",
        lambda rows, user: _in_readable_corpus(rows, user, "analyzed_corpus"),
        parents=("analyzed_corpus",),
        own_rights=True,
        change=OWN_RIGHTS,
    ),
    "annotations.annotation": Policy(
        f"{_INHERITED} Corpus READ is enough to read it. One made by a private "
        "analysis or extract also needs access to that. Structure is read-only.",
        annotations.browse_annotations,
        **_ANNOTATION_RIGHTS,
    ),
    "annotations.corpusreference": Policy(
        "Needs READ on the corpus, on the annotation that cites, and on both documents "
        "themselves. Written by the enrichment, never by hand.",
        links.citations,
        parents=("corpus", "source_annotation", "target_document", "target_corpus"),
    ),
    "annotations.labelset": Policy(
        "Its own rights. One that was made for a corpus, and is in use there, also "
        "follows that corpus for READ and UPDATE. A public corpus shows its label "
        "set to everyone.",
        lambda rows, user: rows.filter(labels.label_sets(user, P.READ)),
        change=labels.RIGHTS,
        parents=("corpus",),
        own_rights=True,
    ),
    "annotations.note": Policy(
        f"{_INHERITED} Its author keeps every right to it. Grants on the note "
        "itself do not count.",
        lambda rows, user: rows.filter(notes.readable_notes(user)),
        change=notes.CHANGES,
        read=notes.can_read_note,
        parents=("document", "corpus"),
        own_rights=True,
    ),
    "annotations.relationship": Policy(
        f"{_INHERITED} One made by a private analysis or extract also needs "
        "access to that. Structure is read-only.",
        annotations.browse,
        **_ANNOTATION_RIGHTS,
    ),
    "annotations.noterevision": Policy(
        "Read with its note. Written once, when the note is saved.",
        notes.note_revisions,
        parents=("note",),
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
            change=WHOEVER_READS_IT,
        ),
    ),
    "badges.badge": Policy(
        "Its own rights, and READ also needs its corpus. Changing it takes UPDATE on "
        "that corpus, or a superuser if it has none.",
        _in_readable_corpus,
        change=_run_by_its_corpus(P.UPDATE),
        parents=("corpus",),
        own_rights=True,
    ),
    "badges.userbadge": Policy(
        "Shown with the profile of the person. An award for a corpus, or of a badge "
        "of a corpus, also takes READ on that corpus. Awarded and revoked by whoever "
        "runs the badge.",
        discovery.awards,
        parents=("user", "badge", "corpus"),
    ),
    "conversations.chatmessage": Policy(
        "Read by whoever can read the conversation, its author, and by grant. Its "
        "public flag does not count, and a deleted one is closed to everyone.",
        discussions.messages,
        parents=("conversation",),
        own_rights=True,
        change=OWN_RIGHTS,
    ),
    "conversations.conversation": Policy(
        "A chat is private to its creator and grants. A thread is for whoever can read "
        "the corpus and the document it is about, its creator included, and for those "
        "it was shared with. The public flag opens a chat only to people who are signed "
        "in. A deleted one is closed to everyone.",
        discussions.conversations,
        change=discussions.CHANGES,
        parents=("chat_with_corpus", "chat_with_document"),
        own_rights=True,
    ),
    "conversations.corpusmoderator": Policy(
        "Read by the owner of the corpus and by the moderator. The owner appoints.",
        discussions.moderators,
        change=OwnerOf("corpus", P.PERMISSION),
        parents=("corpus",),
    ),
    "conversations.moderationaction": Policy(
        "Read by whoever moderates the conversation: its creator, the owner and the "
        "moderators of what a thread is about, and superusers. Never changed.",
        discussions.moderation_actions,
        parents=("conversation",),
    ),
    "conversations.userreputation": Policy(
        "Shown with the profile of the person. A score for a corpus also takes READ "
        "on that corpus. Computed, never changed by hand.",
        discovery.reputations,
        parents=("corpus",),
    ),
    "corpuses.artifact": Policy(
        "Read with its corpus, whatever its public flag says. Changed by whoever made "
        "it and by superusers, while they can read the corpus.",
        discovery.parts_of_a_corpus,
        change=AUTHOR | ADMINISTRATOR,
        parents=("corpus",),
        own_rights=True,
    ),
    "corpuses.corpusaction": Policy(
        "Its own rights, and READ also needs the corpus. UPDATE on the corpus is "
        "enough to read and delete it. If it runs on all corpuses, only a superuser "
        "can delete it.",
        corpus_actions.actions_shown,
        change=corpus_actions.CHANGES,
        parents=("corpus",),
        own_rights=True,
    ),
    "corpuses.corpusactionexecution": Policy(
        "Its own rights, and READ also needs the corpus.",
        _in_readable_corpus,
        parents=("corpus",),
        own_rights=True,
        change=OWN_RIGHTS,
    ),
    "corpuses.corpusactiontemplate": Policy(
        "A catalog for everyone who is signed in. Changed in the admin site.",
        _signed_in,
    ),
    "corpuses.corpuscategory": Policy(
        "A catalog for everyone. Superusers manage it.",
        lambda rows, user: rows,
        change=ADMINISTRATOR,
    ),
    "corpuses.corpusfolder": Policy(
        "The corpus decides. A folder has no rights of its own.",
        discovery.parts_of_a_corpus,
        change=Via("corpus"),
        parents=("corpus",),
    ),
    "documents.documentanalysisrow": Policy(
        "READ needs its document and the analysis or extract it came from.",
        sources.analysis_rows,
        parents=("document", "analysis", "extract"),
        change=OWN_RIGHTS,
    ),
    "documents.documentpath": Policy(
        "Read with its corpus. Where a document was before also needs the document. "
        "The services that file documents ask for UPDATE on the corpus.",
        lambda rows, user: corpuses.readable_paths(user, own=True, among=rows),
        parents=("corpus", "document"),
    ),
    "documents.documentrelationship": Policy(
        "Takes its rights from both documents and the corpus, all of them.",
        links.document_links,
        change=links.CHANGES,
        parents=("source_document", "target_document", "corpus"),
    ),
    "documents.documentsummaryrevision": Policy(
        "Read with its document and its corpus, as the summary is. Written once, when "
        "the summary is saved.",
        lambda rows, user: rows.filter(annotations.readable_parents(user)),
        parents=("document", "corpus"),
    ),
    "extracts.column": Policy(
        "Read with its schema, or, for a metadata field, with the corpus. In an "
        "extraction schema its own rights open it as well. It changes with the schema "
        "or the corpus. Only its author deletes a column of an extraction schema.",
        sources.columns,
        change=sources.COLUMN_CHANGES,
        parents=("fieldset",),
        own_rights=True,
    ),
    "extracts.datacell": Policy(
        "Read with its extract and with READ on the document itself. Correcting it takes "
        "UPDATE on the extract, and anything else rights of its own. A metadata value "
        "is read and changed with the corpus, and changing it also takes READ on the "
        "document itself, for as long as the corpus has it.",
        sources.datacell_details,
        change=sources.CELL_CHANGES,
        parents=("document", "extract"),
        own_rights=True,
    ),
    "extracts.extract": Policy(
        "Its own rights, and READ also needs its corpus. Never for visitors.",
        lambda rows, user: _signed_in(_in_readable_corpus(rows, user), user),
        parents=("corpus",),
        own_rights=True,
        change=OWN_RIGHTS,
    ),
    "extracts.fieldset": Policy(
        "Its own rights, and READ on a metadata schema also needs its corpus.",
        sources.fieldsets,
        parents=("corpus",),
        own_rights=True,
        change=OWN_RIGHTS,
    ),
    "feedback.userfeedback": Policy(
        "Its own rights, and whoever can read the annotation can read it.",
        lambda rows, user: rows.filter(notes.readable_feedback(rows.model, user)),
        parents=("commented_annotation",),
        own_rights=True,
        change=OWN_RIGHTS,
    ),
    "notifications.notification": Policy(
        "Its recipient alone.",
        discovery.for_recipient,
        change=WHOEVER_READS_IT,
        parents=("recipient",),
    ),
    "research.researchreport": Policy(
        "Its creator alone, for as long as they can read everything it quotes.",
        discovery.personal_reports,
        change=WHOEVER_READS_IT,
        parents=("corpus",),
    ),
    "users.assignment": Policy(
        "Both sides of the assignment, and superusers. No longer in use.",
        discovery.assignments,
        parents=("assignor", "assignee"),
    ),
    "users.user": Policy(
        "Active accounts: one's own, and public profiles.",
        discovery.visible_accounts,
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
        "the user can read. Whoever imports an authority adds some, and authority "
        "administrators change and delete them (enrichment/authorities.py)."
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


def parents_of(model) -> tuple[str, ...]:
    """The fields that lead to what the rows of ``model`` belong to."""
    policy = POLICIES.get(model._meta.label_lower)
    return policy.parents if policy is not None else ()


def takes_grants(model) -> bool:
    """Whether a grant on a row of ``model`` gives anything.

    Only a model whose rule counts grants has the tables that hold them
    (``tests/permissioning/test_unread_grants.py``).
    """
    policy_for(model)  # Refuses a model that nobody decided on.
    return grant_table(model) is not None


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
    policy = policy_for(rows.model)
    shown = policy.rows(rows, actor)
    # ``by_own_rights`` leaves out the rows behind a wall by itself.
    return shown if policy is STANDARD else shown.filter(fence(rows.model, actor))


def can(user, row, action, *, readable: bool = False) -> bool:
    """Whether ``user`` may do ``action`` to ``row``.

    An unknown user may do nothing, and neither may a deactivated account.

    Nobody changes what they cannot read. A policy says who may change a row, and
    the row may have closed since, with its corpus or its document. ``readable`` says
    that somebody has just found it among the readable ones, as in ``rights``, and is for
    any action but READ.
    """
    policy = policy_for(type(row))
    actor = resolve_user_for_user_can(user)
    if actor is None or is_deactivated(actor):
        return False
    with deciding():
        if walled(actor, row, action):
            return False
        if action != P.READ and not policy.change.allows(actor, row, action):
            return False
        if readable:
            return True
        return policy.read(actor, row) if policy.read else _is_listed(actor, row)


@deciding()
def allowed(rows, user, action):
    """The ``rows`` on which ``can`` allows ``action``, all of them at once."""
    if action == P.READ:
        return visible(rows, user)
    actor = resolve_user_for_user_can(user)
    if actor is None or is_deactivated(actor):
        return rows.none()
    policy = policy_for(rows.model)
    # The standard rule asks for READ along with any other action.
    listed = rows if policy is STANDARD else visible(rows, actor)
    return listed.filter(
        policy.change.where(rows.model, actor, action),
        fence(rows.model, actor, action),
    )


@deciding()
def rights(
    rows: Iterable[Any], user, *, readable: bool = False
) -> dict[Any, frozenset[P]]:
    """What ``user`` may do with each of ``rows``, loaded rows of one model, by ID.

    The answers are those of ``can``, and the number of queries does not grow with
    the rows. READ is asked again, because a surface may show a row for a reason of
    its own, unless ``readable`` says that somebody has just found out.
    """
    rows = list(rows)
    actor = resolve_user_for_user_can(user)
    held: dict[Any, frozenset[P]] = {row.pk: frozenset() for row in rows}
    if actor is None or is_deactivated(actor) or not rows:
        return held
    model = type(rows[0])
    listed = set(held)
    if not readable:
        stored = without_tree_walk(model._default_manager.filter(pk__in=held))
        listed = set(visible(stored, actor).values_list("pk", flat=True))
    shown = [row for row in rows if row.pk in listed]
    change = policy_for(model).change
    if change is NOBODY:
        return held | dict.fromkeys(listed, frozenset((P.READ,)))
    changes = [action for action in VERBS if action != P.READ]
    load_for_checks(shown, actor, changes)
    # As in ``can``. Most people are behind no wall.
    walls = [action for action in changes if applies(actor, model, action)]
    # Most rows of a page are alike in everything that the rule goes by.
    facts = sorted(change.facts())
    if "pk" in facts:
        facts = ["pk"]
    answers: dict[Any, frozenset[P]] = {}
    for row in shown:
        key = tuple(getattr(row, fact) for fact in facts)
        if key not in answers:
            may_do = (each for each in changes if change.allows(actor, row, each))
            answers[key] = frozenset((P.READ, *may_do))
        closed = [action for action in walls if walled(actor, row, action)]
        held[row.pk] = answers[key].difference(closed)
    return held


def rights_by_name(user, row, held: Iterable[P]) -> list[str]:
    """What the API calls the rights ``held`` to ``row``, such as ``update_corpus``.

    Sharing and publishing are for rows with grants.

    An annotation or relationship is shown as a part of its document. Whoever is shown
    one reads it, also in an earlier version of the document, where nobody changes it.
    """
    model, options = type(row), row._meta
    shown = set(held)
    if policy_for(model).inherits:
        shown.add(P.READ)
    elif not takes_grants(model):
        shown &= CRUD
    names = {f"{VERBS[action]}_{options.model_name}" for action in shown}
    # Whoever publishes any row of a model holds that right on the model itself.
    publish = f"publish_{options.model_name}"
    if takes_grants(model) and (
        f"{options.app_label}.{publish}" in model_permission_grants(user)
    ):
        names.add(publish)
    return sorted(names)


def load_for_checks(rows, user, actions):
    """Load once what ``can`` would look up for each of ``rows`` of one model.

    That is the grants and the walls, and the same for what the rows belong to where
    the rule asks about it (``Rule.paths``).
    """
    if not rows:
        return
    _load_rights(rows, user, actions)
    change = policy_for(type(rows[0])).change
    asked: defaultdict[tuple[Any, Any], set[P]] = defaultdict(set)
    for path in change.paths():
        asked[path.steps, path.parents] |= path.actions
    for (steps, parents), others in asked.items():
        found = rows
        for step in steps:
            found = parents.many(found, step) if found else []
        if found:
            _load_rights(found, user, {*actions, *others})
    change.prepare(rows, user)


def _load_rights(rows, user, actions):
    look_up_walls(user, rows, actions)
    if user.is_authenticated and takes_grants(type(rows[0])):
        load_grants(rows, user)

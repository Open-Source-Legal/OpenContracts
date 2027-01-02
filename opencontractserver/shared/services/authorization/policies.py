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

from collections.abc import Callable, Iterable
from typing import Any, NamedTuple

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.db import transaction
from django.db.models import Prefetch, Q, prefetch_related_objects

from opencontractserver.corpuses.models import Corpus
from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.shared.grant_cache import (
    GrantSnapshot,
    grant_table,
    load_grants,
)
from opencontractserver.shared.request_memo import deciding, request_memo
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
from .actions import INHERITED, VERBS
from .ethical_walls import applies, fence, look_up_walls, walled
from .roles import is_authority_admin, is_creator, owned_rows, owns, site_admin
from .standard import authorized, authorized_rows, holds, readable


def _nobody(user, row, action):
    return False


class Policy(NamedTuple):
    """How access to one model is decided."""

    # For people: shown by ``explain``.
    rule: str
    # (rows, user) -> the rows the user may read.
    rows: Callable[..., Any]
    # (user, row, action) -> whether the user may do it, for any action but READ. It says
    # who may change a row. ``can`` asks for READ besides.
    change: Callable[..., bool] = _nobody
    # Fields that lead to what the row belongs to. ``change`` asks about the rights to
    # them, ``explain_access`` explains them, and the audit trail looks for walls there.
    # What a wall covers follows from them as well (``wall_cover.py``).
    parents: tuple[str, ...] = ()
    # The fields that ``change`` asks about, where that is not all ``parents``.
    asks: tuple[str, ...] | None = None
    # (rows) -> anything. Loads at once what else ``change`` looks up for each row.
    prepare: Callable[..., Any] | None = None
    # (user, row) -> READ on a loaded row, where that takes no look at the list.
    read: Callable[..., bool] | None = None
    # (rows, user, action) -> ``change`` for all ``rows`` that the user can read, as a
    # query. A policy has both or neither.
    changeable: Callable[..., Any] = lambda rows, user, action: rows.none()
    # (row) -> everything in the row that ``change`` goes by. It gives one answer for all
    # rows with the same, so a page of them asks once.
    alike: Callable[[Any], Any] = lambda row: row.pk
    # Whether the document and the corpus of the row decide (``annotation_rights``).
    inherits: bool = False
    # Whether creator, public flag and grants of the row itself count.
    own_rights: bool = False

    def asked(self) -> tuple[str, ...]:
        """The fields whose rights ``change`` goes by. A page loads them at once."""
        if self.asks is not None:
            return self.asks
        return () if self.change is _nobody else self.parents


def _standard_rows(rows, user):
    return rows.filter(readable(rows.model, user))


def _is_listed(user, row) -> bool:
    model, memo = type(row), request_memo("listed rows")
    key = (user.pk, model, row.pk)
    if key in memo:
        connection = transaction.get_connection(row._state.db)
        if not memo[key][0].valid(connection):
            # Then so is what was looked up with it, as in ``grant_cache``.
            outdated = {
                pk
                for (holder, kind, pk), (read, _) in memo.items()
                if (holder, kind) == key[:2] and not read.valid(connection)
            }
            _remember_listed(user, model, outdated, connection)
        return memo[key][1]
    rows = without_tree_walk(model._default_manager.all())
    return visible(rows.filter(pk=row.pk), user).exists()


def _look_up_listed(rows, user) -> None:
    """Remember ``_is_listed`` for ``rows`` of one model, which many others ask about."""
    model = type(rows[0])
    if policy_for(model).read is not None:
        return
    memo = request_memo("listed rows")
    connection = transaction.get_connection(rows[0]._state.db)
    unknown = set()
    for row in rows:
        known = memo.get((user.pk, model, row.pk))
        if known is None or not known[0].valid(connection):
            unknown.add(row.pk)
    if unknown:
        _remember_listed(user, model, unknown, connection)


def _remember_listed(user, model, pks, connection) -> None:
    # Taken before the query. A change of rights during it makes the answers invalid.
    read = GrantSnapshot(connection)
    stored = without_tree_walk(model._default_manager.filter(pk__in=pks))
    listed = set(visible(stored, user).values_list("pk", flat=True))
    request_memo("listed rows").update(
        {(user.pk, model, pk): (read, pk in listed) for pk in pks}
    )


def _changeable_by_own_rights(rows, user, action):
    """``holds`` for many rows."""
    return rows.filter(authorized(rows.model, user, action))


# Creator and grants of the row itself decide who changes it.
_OWN_RIGHTS: dict[str, Any] = {
    "change": holds,
    "asks": (),
    "changeable": _changeable_by_own_rights,
}


# Whoever reads it.
_READERS: dict[str, Any] = {
    "change": lambda user, row, action: True,
    "changeable": lambda rows, user, action: rows,
}

# The corpus decides about what is in it.
_WITH_ITS_CORPUS: dict[str, Any] = {
    "change": lambda user, row, action: row.corpus.user_can(user, action),
    "changeable": lambda rows, user, action: rows.filter(
        corpus__in=authorized_rows(Corpus, user, action)
    ),
}


def _run_by_its_corpus(right: P) -> dict[str, Any]:
    """Any change takes ``right`` on the corpus of the row.

    One without a corpus works for everyone, so it is administered. Having made it gives no
    right to it, or a former administrator would keep it.
    """

    def change(user, row, action):
        if row.corpus is not None:
            return row.corpus.user_can(user, right)
        return site_admin(user)

    def changeable(rows, user, action):
        runs_it = Q(corpus__in=authorized_rows(Corpus, user, right))
        return rows.filter(
            runs_it | Q(corpus__isnull=True) if site_admin(user) else runs_it
        )

    return {"change": change, "changeable": changeable}


def _poster_change(user, poster, action):
    return is_creator(user, poster) or site_admin(user)


def _changeable_posters(rows, user, action):
    return rows if site_admin(user) else rows.filter(creator_id=user.pk)


def _appointment(user, moderator, action):
    return owns(user, moderator.corpus, P.PERMISSION, attempt=False)


def _appointments(rows, user, action):
    corpuses = owned_rows(without_tree_walk(Corpus.objects.all()), user, P.PERMISSION)
    return rows.filter(corpus__in=corpuses)


_ADMINISTERED: dict[str, Any] = {
    "change": lambda user, row, action: site_admin(user),
    "changeable": lambda rows, user, action: (
        rows if site_admin(user) else rows.none()
    ),
}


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
    read=lambda user, row: holds(user, row, P.READ),
    own_rights=True,
    **_OWN_RIGHTS,
)

_INHERITED = "Takes its rights from its document and its corpus, both of them."
_ANNOTATION_RIGHTS: dict[str, Any] = {
    "change": annotation_rights.can_change_row,
    "changeable": annotation_rights.changeable,
    "alike": annotation_rights.what_decides,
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
        **_OWN_RIGHTS,
    ),
    "agents.agentconfiguration": Policy(
        "A global agent is for everyone, a corpus agent for whoever can read the "
        "corpus. Changing it takes CRUD on that corpus, or a superuser if it has none. "
        "While it is switched off, only those who may change it see it.",
        discovery.agents_shown,
        **_run_by_its_corpus(P.CRUD),
        parents=("corpus",),
        own_rights=True,
    ),
    "analyzer.analysis": Policy(
        "Its own rights, and READ also needs its corpus.",
        lambda rows, user: _in_readable_corpus(rows, user, "analyzed_corpus"),
        parents=("analyzed_corpus",),
        own_rights=True,
        **_OWN_RIGHTS,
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
        change=labels.can_change_label_set,
        changeable=labels.changeable_label_sets,
        parents=("corpus",),
        own_rights=True,
    ),
    "annotations.note": Policy(
        f"{_INHERITED} Its author keeps every right to it. Grants on the note "
        "itself do not count.",
        lambda rows, user: rows.filter(notes.readable_notes(user)),
        change=notes.can_change_note,
        changeable=notes.changeable_notes,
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
            **_READERS,
        ),
    ),
    "badges.badge": Policy(
        "Its own rights, and READ also needs its corpus. Changing it takes UPDATE on "
        "that corpus, or a superuser if it has none.",
        _in_readable_corpus,
        **_run_by_its_corpus(P.UPDATE),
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
        **_OWN_RIGHTS,
    ),
    "conversations.conversation": Policy(
        "A chat is private to its creator and grants. A thread is for whoever can read "
        "the corpus and the document it is about, its creator included, and for those "
        "it was shared with. The public flag opens a chat only to people who are signed "
        "in. A deleted one is closed to everyone.",
        discussions.conversations,
        change=discussions.can_change_conversation,
        changeable=discussions.changeable_conversations,
        parents=("chat_with_corpus", "chat_with_document"),
        asks=(),
        own_rights=True,
    ),
    "conversations.corpusmoderator": Policy(
        "Read by the owner of the corpus and by the moderator. The owner appoints.",
        discussions.moderators,
        change=_appointment,
        changeable=_appointments,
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
        change=_poster_change,
        changeable=_changeable_posters,
        parents=("corpus",),
        asks=(),
        own_rights=True,
    ),
    "corpuses.corpusaction": Policy(
        "Its own rights, and READ also needs the corpus. UPDATE on the corpus is "
        "enough to read and delete it. If it runs on all corpuses, only a superuser "
        "can delete it.",
        corpus_actions.actions_shown,
        change=corpus_actions.can_change_action,
        changeable=corpus_actions.changeable_actions,
        parents=("corpus",),
        own_rights=True,
    ),
    "corpuses.corpusactionexecution": Policy(
        "Its own rights, and READ also needs the corpus.",
        _in_readable_corpus,
        parents=("corpus",),
        own_rights=True,
        **_OWN_RIGHTS,
    ),
    "corpuses.corpusactiontemplate": Policy(
        "A catalog for everyone who is signed in. Changed in the admin site.",
        _signed_in,
    ),
    "corpuses.corpuscategory": Policy(
        "A catalog for everyone. Superusers manage it.",
        lambda rows, user: rows,
        **_ADMINISTERED,
    ),
    "corpuses.corpusfolder": Policy(
        "The corpus decides. A folder has no rights of its own.",
        discovery.parts_of_a_corpus,
        **_WITH_ITS_CORPUS,
        parents=("corpus",),
    ),
    "documents.documentanalysisrow": Policy(
        "READ needs its document and the analysis or extract it came from.",
        sources.analysis_rows,
        parents=("document", "analysis", "extract"),
        **_OWN_RIGHTS,
    ),
    "documents.documentpath": Policy(
        "Read with its corpus. Where a document was before also needs the document. "
        "The services that file documents ask for UPDATE on the corpus.",
        corpuses.filed_documents,
        parents=("corpus", "document"),
    ),
    "documents.documentrelationship": Policy(
        "Takes its rights from both documents and the corpus, all of them.",
        links.document_links,
        change=links.can_change_document_link,
        changeable=links.changeable_document_links,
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
        change=sources.can_change_column,
        changeable=sources.changeable_columns,
        parents=("fieldset",),
        own_rights=True,
    ),
    "extracts.datacell": Policy(
        "Read with its extract and with READ on the document itself. Correcting it takes "
        "UPDATE on the extract, and anything else rights of its own. A metadata value "
        "is read and changed with the corpus, and changing it also takes READ on the "
        "document itself, for as long as the corpus has it.",
        sources.datacell_details,
        change=sources.can_change_datacell,
        prepare=sources.look_up_filed,
        changeable=sources.changeable_datacells,
        asks=("document", "extract", "column"),
        parents=("document", "extract"),
        own_rights=True,
    ),
    "extracts.extract": Policy(
        "Its own rights, and READ also needs its corpus. Never for visitors.",
        lambda rows, user: _signed_in(_in_readable_corpus(rows, user), user),
        parents=("corpus",),
        own_rights=True,
        **_OWN_RIGHTS,
    ),
    "extracts.fieldset": Policy(
        "Its own rights, and READ on a metadata schema also needs its corpus.",
        sources.fieldsets,
        parents=("corpus",),
        own_rights=True,
        **_OWN_RIGHTS,
    ),
    "feedback.userfeedback": Policy(
        "Its own rights, and whoever can read the annotation can read it.",
        lambda rows, user: rows.filter(notes.readable_feedback(rows.model, user)),
        parents=("commented_annotation",),
        own_rights=True,
        **_OWN_RIGHTS,
    ),
    "notifications.notification": Policy(
        "Its recipient alone.",
        discovery.for_recipient,
        **_READERS,
        parents=("recipient",),
        asks=(),
    ),
    "research.researchreport": Policy(
        "Its creator alone, for as long as they can read everything it quotes.",
        discovery.personal_reports,
        **_READERS,
        parents=("corpus",),
        asks=(),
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
    # ``readable`` leaves out the rows behind a wall by itself.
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
        if action != P.READ and not policy.change(actor, row, action):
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
    return policy.changeable(listed, actor, action).filter(
        fence(rows.model, actor, action)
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
    if policy_for(model).change is _nobody:
        return held | dict.fromkeys(listed, frozenset((P.READ,)))
    changes = [action for action in VERBS if action != P.READ]
    load_for_checks(shown, actor, changes)
    # As in ``can``. Most people are behind no wall, and most rows are alike.
    walls = [action for action in changes if applies(actor, model, action)]
    policy = policy_for(model)
    answers: dict[Any, frozenset[P]] = {}
    for row in shown:
        key = policy.alike(row)
        if key not in answers:
            may_do = (each for each in changes if policy.change(actor, row, each))
            answers[key] = frozenset((P.READ, *may_do))
        closed = [action for action in walls if walled(actor, row, action)]
        held[row.pk] = answers[key].difference(closed)
    return held


def load_for_checks(rows, user, actions):
    """Load once what ``can`` would look up for each of ``rows`` of one model.

    That is the grants and the walls, and the same for what the rows belong to where
    the rule asks about it (``Policy.asked``).
    """
    if not rows:
        return
    model = type(rows[0])
    policy = policy_for(model)
    look_up_walls(user, rows, actions)
    if user.is_authenticated and takes_grants(model):
        load_grants(rows, user)
    for field in policy.asked():
        wanted = actions
        if policy.inherits:
            if field in annotation_rights.PARENTS:
                # Whatever is asked of the row, its rule asks these for all of them.
                wanted = INHERITED
            loaded = annotation_rights.parents_for_request(rows, field)
        else:
            related = model._meta.get_field(field).related_model
            stored = without_tree_walk(related._base_manager.all())
            prefetch_related_objects(rows, Prefetch(field, queryset=stored))
            loaded = [getattr(row, field) for row in rows]
        parents = [row for row in loaded if row is not None]
        if parents:
            _look_up_listed(parents, user)
            load_for_checks(parents, user, wanted)
    if policy.prepare is not None:
        policy.prepare(rows)

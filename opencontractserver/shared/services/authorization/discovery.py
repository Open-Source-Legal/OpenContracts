"""Special discovery rules. These scopes never confer mutation rights."""

from django.contrib.auth import get_user_model
from django.db.models import Exists, OuterRef, Q

from opencontractserver.analyzer.models import Analysis
from opencontractserver.badges.models import Badge
from opencontractserver.conversations.models import Conversation
from opencontractserver.corpuses.models import Corpus, CorpusUserObjectPermission
from opencontractserver.documents.models import Document
from opencontractserver.extracts.models import Extract
from opencontractserver.shared.db_portability import ArraySubquery
from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.types.enums import PermissionTypes as P

from .corpuses import covered_paths
from .ethical_walls import fence, scope_fence, walled_rows
from .roles import site_admin
from .sources import analyses_by_own_rights, extracts_by_own_rights
from .standard import rows_by_own_rights


def for_recipient(rows, user):
    return (
        rows.filter(recipient=user)
        if getattr(user, "is_authenticated", False)
        else rows.none()
    )


def sources_out_of_reach(user):
    """What closes a report that quotes it, by the field that records the quote."""

    def hidden(model, readable):
        return without_tree_walk(
            model._base_manager.exclude(pk__in=readable.values("pk"))
        )

    return {
        "searched_corpus_ids": hidden(Corpus, rows_by_own_rights(Corpus, user)),
        "cited_document_ids": walled_rows(Document, user),
        "cited_analysis_ids": hidden(Analysis, analyses_by_own_rights(user)),
        "cited_extract_ids": hidden(Extract, extracts_by_own_rights(user)),
    }


def personal_reports(rows, user):
    """The user's own reports, while they may still read what the reports quote.

    A report repeats passages and titles, in its text and in the agent's notes,
    so it closes as a whole. It needs READ on its corpus and on every corpus the
    run searched, no wall around a document it cites, and access to any private
    analysis or extract that a cited annotation came from. The run records these
    as it works, and ``ResearchReportService.keep_closed`` covers deletion.
    """
    if not getattr(user, "is_authenticated", False):
        return rows.none()
    return rows.filter(
        *(
            ~Q(**{f"{field}__overlap": ArraySubquery(sources.values("pk"))})
            for field, sources in sources_out_of_reach(user).items()
        ),
        creator=user,
        corpus__in=rows_by_own_rights(Corpus, user),
        sources_withdrawn=False,
    )


def agents_shown(rows, user):
    """Active agents to whoever may use them, and one that is switched off to whoever may
    change it (``policies.py::_run_by_its_corpus``), or nobody could switch it on again.

    To use an agent, ask for ``is_active`` as well.
    """
    usable = Q(scope="GLOBAL")
    if not getattr(user, "is_authenticated", False):
        return rows.filter(usable, is_active=True)
    usable |= Q(scope="CORPUS", corpus__in=rows_by_own_rights(Corpus, user))
    managed = Q(scope="CORPUS", corpus__in=rows_by_own_rights(Corpus, user, P.CRUD))
    if site_admin(user):
        managed |= Q(scope="GLOBAL") & fence(rows.model, user, P.CRUD)
    return rows.filter(Q(usable, is_active=True) | Q(managed, is_active=False))


def agent_results(rows, user):
    """A result is read by whoever can read the corpus and what the run was about.

    A run can answer a thread with a narrower audience than its corpus, and an
    installation-wide action runs on documents of other corpuses.
    """
    member = covered_paths(user, OuterRef("corpus_action__corpus_id")).filter(
        document_id=OuterRef("document_id")
    )
    about_thread = Q(triggering_conversation__isnull=True) | Q(
        triggering_conversation__in=Conversation.objects.visible_to_user(user)
    )
    if getattr(user, "is_authenticated", False):
        about_thread |= Q(creator=user) & scope_fence(
            user,
            corpus="triggering_conversation__chat_with_corpus",
            document="triggering_conversation__chat_with_document",
        )
    return rows.filter(
        Q(document__isnull=True)
        | Exists(member)
        | Q(document__in=rows_by_own_rights(Document, user)),
        about_thread,
        corpus_action__corpus__in=rows_by_own_rights(Corpus, user),
    )


def parts_of_a_corpus(rows, user):
    """Folders and posters are read with their corpus, whoever created them."""
    return rows.filter(corpus__in=rows_by_own_rights(Corpus, user))


def visible_accounts(rows, user):
    """One's own account and the public profiles, unless they are deactivated."""
    visible = Q(is_profile_public=True)
    if getattr(user, "is_authenticated", False):
        visible |= Q(pk=user.pk)
    return rows.filter(visible, is_active=True)


# Grants on a corpus that make two people colleagues.
_CONTRIBUTES = ("create_corpus", "update_corpus", "remove_corpus")


def profiles(user, corpus_id=None, include_self=True):
    """Private profiles require a shared corpus with direct contribution rights."""
    rows = get_user_model().objects.filter(is_active=True)
    public = Q(is_profile_public=True)
    if not getattr(user, "is_authenticated", False):
        return rows.filter(public)

    writers = CorpusUserObjectPermission.objects.filter(
        permission__codename__in=_CONTRIBUTES
    )

    # As in ``rows_by_own_rights``, a subquery needs no tree columns.
    corpuses = Corpus.objects.without_tree_fields()

    def contributors(ids):
        return Q(
            pk__in=writers.filter(content_object_id__in=ids).values("user_id")
        ) | Q(pk__in=corpuses.filter(pk__in=ids).values("creator_id"))

    shared_ids = corpuses.filter(
        Q(creator=user)
        | Q(pk__in=writers.filter(user=user).values("content_object_id"))
    ).values("pk")
    shared = contributors(shared_ids)
    own = Q(pk=user.pk)
    # Public profiles remain discoverable independently of include_self.
    rows = rows.filter(public | (shared | own if include_self else shared & ~own))
    if corpus_id:
        scope = contributors([corpus_id])
        rows = rows.filter(scope | own if include_self else scope)
    return rows


def reputations(rows, user):
    """A score is shown with the profile, and one earned in a corpus with that corpus."""
    return rows.filter(
        Q(corpus__isnull=True) | Q(corpus__in=rows_by_own_rights(Corpus, user)),
        user__in=profiles(user),
    )


def awards(rows, user):
    """Shown like a score, and a badge that belongs to a corpus with that corpus too. An
    award names its badge, so a wall around the badge hides it."""
    return reputations(rows, user).filter(
        Q(badge__corpus__isnull=True)
        | Q(badge__corpus__in=rows_by_own_rights(Corpus, user)),
        ~Q(badge__in=walled_rows(Badge, user)),
    )


def assignments(rows, user):
    """The legacy assignment directory includes both sides of each assignment."""
    if not getattr(user, "is_authenticated", False):
        return rows.none()
    if site_admin(user):
        return rows
    return rows.filter(Q(assignor=user) | Q(assignee=user))

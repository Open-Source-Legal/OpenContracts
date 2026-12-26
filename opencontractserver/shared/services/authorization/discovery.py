"""Special discovery rules. These scopes never confer mutation rights."""

from django.db.models import Q

from opencontractserver.shared.db_portability import ArraySubquery
from opencontractserver.shared.db_utils import without_tree_walk


def for_recipient(rows, user):
    return (
        rows.filter(recipient=user)
        if getattr(user, "is_authenticated", False)
        else rows.none()
    )


def sources_out_of_reach(user):
    """What closes a report that quotes it, by the field that records the quote."""
    from opencontractserver.analyzer.models import Analysis
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document
    from opencontractserver.extracts.models import Extract

    from .ethical_walls import walled_rows
    from .sources import visible_analyses_for, visible_extracts_for
    from .standard import readable_rows

    def hidden(model, readable):
        return without_tree_walk(
            model._base_manager.exclude(pk__in=readable.values("pk"))
        )

    return {
        "searched_corpus_ids": hidden(Corpus, readable_rows(Corpus, user)),
        "cited_document_ids": walled_rows(Document, user),
        "cited_analysis_ids": hidden(Analysis, visible_analyses_for(user)),
        "cited_extract_ids": hidden(Extract, visible_extracts_for(user)),
    }


def personal_reports(rows, user):
    """The user's own reports, while they may still read what the reports quote.

    A report repeats passages and titles, in its text and in the agent's notes,
    so it closes as a whole. It needs READ on its corpus and on every corpus the
    run searched, no wall around a document it cites, and access to any private
    analysis or extract that a cited annotation came from. The run records these
    as it works, and ``ResearchReportService.keep_closed`` covers deletion.
    """
    from opencontractserver.corpuses.models import Corpus

    from .standard import readable_rows

    if not getattr(user, "is_authenticated", False):
        return rows.none()
    return rows.filter(
        *(
            ~Q(**{f"{field}__overlap": ArraySubquery(sources.values("pk"))})
            for field, sources in sources_out_of_reach(user).items()
        ),
        creator=user,
        corpus__in=readable_rows(Corpus, user),
        sources_withdrawn=False,
    )


def active_agents(rows, user):
    from opencontractserver.corpuses.models import Corpus

    from .standard import readable_rows

    visible = Q(scope="GLOBAL")
    if getattr(user, "is_authenticated", False):
        visible |= Q(scope="CORPUS", corpus__in=readable_rows(Corpus, user))
    return rows.filter(visible, is_active=True)


def agent_results(rows, user):
    """A result is read by whoever can read the corpus and what the run was about.

    A run can answer a thread with a narrower audience than its corpus, and an
    installation-wide action runs on documents of other corpuses.
    """
    from django.db.models import Exists, OuterRef

    from opencontractserver.conversations.models import Conversation
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document

    from .corpuses import covered_paths
    from .ethical_walls import scope_fence
    from .standard import readable_rows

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
        | Q(document__in=readable_rows(Document, user)),
        about_thread,
        corpus_action__corpus__in=readable_rows(Corpus, user),
    )


def parts_of_a_corpus(rows, user):
    """Folders and posters are read with their corpus, whoever created them."""
    from opencontractserver.corpuses.models import Corpus

    from .standard import readable_rows

    return rows.filter(corpus__in=readable_rows(Corpus, user))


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
    from django.contrib.auth import get_user_model

    from opencontractserver.corpuses.models import Corpus, CorpusUserObjectPermission

    rows = get_user_model().objects.filter(is_active=True)
    public = Q(is_profile_public=True)
    if not getattr(user, "is_authenticated", False):
        return rows.filter(public)

    writers = CorpusUserObjectPermission.objects.filter(
        permission__codename__in=_CONTRIBUTES
    )

    # As in ``readable_rows``, a subquery needs no tree columns.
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
    from opencontractserver.corpuses.models import Corpus

    from .standard import readable_rows

    return rows.filter(
        Q(corpus__isnull=True) | Q(corpus__in=readable_rows(Corpus, user)),
        user__in=profiles(user),
    )


def awards(rows, user):
    """Shown like a score, and a badge that belongs to a corpus with that corpus too."""
    from opencontractserver.corpuses.models import Corpus

    from .standard import readable_rows

    return reputations(rows, user).filter(
        Q(badge__corpus__isnull=True) | Q(badge__corpus__in=readable_rows(Corpus, user))
    )


def assignments(rows, user):
    """The legacy assignment directory includes both sides of each assignment."""
    from .roles import site_admin

    if not getattr(user, "is_authenticated", False):
        return rows.none()
    if site_admin(user):
        return rows
    return rows.filter(Q(assignor=user) | Q(assignee=user))

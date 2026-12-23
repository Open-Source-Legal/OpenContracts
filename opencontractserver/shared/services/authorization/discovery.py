"""Special discovery rules. These scopes never confer mutation rights."""

from django.contrib.postgres.expressions import ArraySubquery
from django.db.models import Exists, OuterRef, Q


def for_recipient(rows, user):
    return (
        rows.filter(recipient=user)
        if getattr(user, "is_authenticated", False)
        else rows.none()
    )


def personal_reports(rows, user):
    """The user's own reports, while they may still read what the reports quote.

    A report repeats passages and titles, in its text and in the agent's notes,
    so it closes as a whole. It needs READ on its corpus and on every corpus the
    run searched, no wall around a document it cites, and access to any private
    analysis or extract that a cited annotation came from. What the run searched
    and cited is recorded while it works (``ResearchReportService``), and stays
    recorded when a source is trashed or deleted.
    """
    from opencontractserver.annotations.models import Annotation
    from opencontractserver.corpuses.models import Corpus

    from .ethical_walls import scope_fence
    from .sources import source_visible
    from .standard import readable_rows

    if not getattr(user, "is_authenticated", False):
        return rows.none()
    corpuses = readable_rows(Corpus, user)
    cited = Annotation.objects.filter(cited_in_research_reports=OuterRef("pk"))
    return rows.filter(
        scope_fence(user, document="source_documents"),
        ~Exists(cited.exclude(source_visible(user))),
        creator=user,
        corpus__in=corpuses,
        searched_corpus_ids__contained_by=ArraySubquery(corpuses.values("pk")),
    )


def active_agents(rows, user):
    from opencontractserver.corpuses.models import Corpus

    from .standard import readable

    visible = Q(scope="GLOBAL")
    if getattr(user, "is_authenticated", False):
        visible |= Q(
            scope="CORPUS", corpus__in=Corpus.objects.filter(readable(Corpus, user))
        )
    return rows.filter(visible, is_active=True).distinct()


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
    from .standard import readable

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
        | Q(document__in=Document.objects.filter(readable(Document, user))),
        about_thread,
        corpus_action__corpus__in=Corpus.objects.filter(readable(Corpus, user)),
    ).distinct()


def profiles(user, corpus_id, include_self, write_codenames):
    """Private profiles require a shared corpus with direct contribution rights."""
    from django.contrib.auth import get_user_model

    from opencontractserver.corpuses.models import Corpus, CorpusUserObjectPermission

    rows = get_user_model().objects.filter(is_active=True)
    public = Q(is_profile_public=True)
    if not getattr(user, "is_authenticated", False):
        return rows.filter(public)

    writers = CorpusUserObjectPermission.objects.filter(
        permission__codename__in=write_codenames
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
    return rows.distinct()


def assignments(rows, user):
    """The legacy assignment directory includes both sides of each assignment."""
    from .roles import site_admin

    if not getattr(user, "is_authenticated", False):
        return rows.none()
    if site_admin(user):
        return rows
    return rows.filter(Q(assignor=user) | Q(assignee=user))

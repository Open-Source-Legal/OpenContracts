"""Source privacy is independent of access to the source's detail view."""

from django.db.models import Q

from opencontractserver.types.enums import PermissionTypes as P

from .standard import authorized, readable


def visible_analyses_for(user, action=P.READ):
    from opencontractserver.analyzer.models import Analysis

    return Analysis.objects.filter(authorized(Analysis, user, action))


def visible_extracts_for(user, action=P.READ):
    from opencontractserver.extracts.models import Extract

    if getattr(user, "is_anonymous", True):
        return Extract.objects.none()
    return Extract.objects.filter(authorized(Extract, user, action))


def source_details(rows, user, corpus_field, corpus_id=None):
    """Also require READ on the parent corpus when there is one."""
    from opencontractserver.corpuses.models import Corpus

    corpuses = Corpus.objects.filter(readable(Corpus, user))
    parent = Q(**{f"{corpus_field}__in": corpuses})
    if corpus_id is not None:
        return rows.filter(parent, **{f"{corpus_field}_id": corpus_id})
    return rows.filter(parent | Q(**{f"{corpus_field}__isnull": True}))


def source_visible(user, action=P.READ):
    """Structural rows and row authors bypass the source gate, never the enclosing scope."""
    analysis = Q(created_by_analysis__isnull=True) | Q(
        created_by_analysis__in=visible_analyses_for(user, action)
    )
    extract = Q(created_by_extract__isnull=True) | Q(
        created_by_extract__in=visible_extracts_for(user, action)
    )
    allowed = Q(structural=True) | (analysis & extract)
    if getattr(user, "is_authenticated", False):
        allowed |= Q(creator=user)
    return allowed


def apply_source_privacy_gate(qs, user):
    return qs.filter(source_visible(user))


def extract_details(user, corpus_id=None):
    """A readable parent alone cannot disclose private extract results."""
    return source_details(visible_extracts_for(user), user, "corpus", corpus_id)


def extract_annotation_ids(user, extract_id, document_id):
    from opencontractserver.extracts.models import Datacell

    return Datacell.objects.filter(
        extract__in=extract_details(user).filter(pk=extract_id), document_id=document_id
    ).values_list("sources__id", flat=True)

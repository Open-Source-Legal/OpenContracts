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


def fieldset_details(user, *, editable=False):
    """A metadata schema also needs its corpus. Generic edits are for extraction schemas."""
    from opencontractserver.extracts.models import Fieldset

    rows = Fieldset.objects.filter(readable(Fieldset, user))
    if editable:
        return rows.filter(authorized(Fieldset, user, P.UPDATE), corpus__isnull=True)
    return source_details(rows, user, "corpus")


def cell_columns(user):
    """An accessible fieldset supplies its columns, but a cell alone cannot."""
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.extracts.models import Column

    return Column.objects.filter(
        Q(fieldset__in=fieldset_details(user))
        | Q(
            fieldset__corpus__in=Corpus.objects.filter(readable(Corpus, user)),
            is_manual_entry=True,
        )
        | (Q(fieldset__corpus__isnull=True) & readable(Column, user))
    )


def extract_details(user, corpus_id=None):
    """A readable parent alone cannot disclose private extract results."""
    return source_details(visible_extracts_for(user), user, "corpus", corpus_id)


def analysis_details(user, corpus_id=None):
    return source_details(
        visible_analyses_for(user), user, "analyzed_corpus", corpus_id
    )


def export_rows(model, user, corpus_id, analysis_ids, mode):
    """Select labels and their rows from the same live, source-visible scope."""
    from opencontractserver.types.enums import AnnotationFilterMode

    from .annotations import corpus_rows

    mode = AnnotationFilterMode(mode)
    rows = corpus_rows(model, user, corpus_id).filter(corpus_id=corpus_id)
    manual = Q(analysis__isnull=True)
    if mode == AnnotationFilterMode.CORPUS_LABELSET_ONLY:
        return rows.filter(manual)

    # The analysis field selects a mode independently of created_by_analysis,
    # which controls source privacy even for annotations in manual mode.
    selected = Q(
        analysis__in=analysis_details(user, corpus_id).filter(pk__in=analysis_ids or [])
    )
    if mode == AnnotationFilterMode.CORPUS_LABELSET_PLUS_ANALYSES:
        selected |= manual
    return rows.filter(selected)


def analysis_rows(rows, user, *, corpus_id=None):
    """Rows expose their non-null document and the output of exactly one source."""
    from opencontractserver.documents.models import Document

    return rows.filter(
        Q(analysis__in=analysis_details(user, corpus_id), extract__isnull=True)
        | Q(extract__in=extract_details(user, corpus_id), analysis__isnull=True),
        document__in=Document.objects.filter(readable(Document, user)),
    )


def datacell_details(rows, user):
    """Standalone cells expose a non-null document, plus a source or metadata schema."""
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document

    manual = Q(extract__isnull=True) & (
        Q(column__fieldset__corpus__isnull=True)
        | Q(column__fieldset__corpus__in=Corpus.objects.filter(readable(Corpus, user)))
    )
    return rows.filter(
        readable(rows.model, user),
        manual | Q(extract__in=extract_details(user)),
        document__in=Document.objects.filter(readable(Document, user)),
    )


def extract_annotation_ids(user, extract_id, document_id):
    from opencontractserver.extracts.models import Datacell

    return Datacell.objects.filter(
        extract__in=extract_details(user).filter(pk=extract_id), document_id=document_id
    ).values_list("sources__id", flat=True)

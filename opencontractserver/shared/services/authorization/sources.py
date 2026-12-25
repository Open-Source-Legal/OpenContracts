"""Source privacy is independent of access to the source's detail view."""

from django.db.models import Q

from opencontractserver.types.enums import PermissionTypes as P

from .roles import is_creator
from .standard import authorized, authorized_rows, can_access, readable, readable_rows


def visible_analyses_for(user, action=P.READ):
    from opencontractserver.analyzer.models import Analysis

    return authorized_rows(Analysis, user, action)


def visible_extracts_for(user, action=P.READ):
    from opencontractserver.extracts.models import Extract

    if getattr(user, "is_anonymous", True):
        return Extract.objects.none()
    return authorized_rows(Extract, user, action)


def source_details(rows, user, corpus_field, corpus_id=None):
    """Also require READ on the parent corpus when there is one."""
    from opencontractserver.corpuses.models import Corpus

    corpuses = readable_rows(Corpus, user)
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


def fieldsets(rows, user):
    """Extraction schemas have rights of their own. A metadata schema also needs its corpus."""
    return source_details(rows.filter(readable(rows.model, user)), user, "corpus")


def editable_fieldsets(user):
    """Extraction schemas that ``user`` may change. A corpus manages its metadata schema."""
    from opencontractserver.extracts.models import Fieldset

    return readable_rows(Fieldset, user).filter(
        authorized(Fieldset, user, P.UPDATE), corpus__isnull=True
    )


def columns(rows, user):
    """A schema supplies its columns, and a corpus its metadata fields."""
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.extracts.models import Fieldset

    return rows.filter(
        Q(fieldset__in=fieldsets(Fieldset.objects.all(), user))
        | Q(
            fieldset__corpus__in=readable_rows(Corpus, user),
            is_manual_entry=True,
        )
        | (Q(fieldset__corpus__isnull=True) & readable(rows.model, user))
    )


def can_change_column(user, column, action, **options):
    """A metadata field changes with its corpus, a column of an extract with its schema.

    Deleting the latter deletes its values in every extract, so that is for the
    author, as long as they may still change the schema.
    """
    fieldset = column.fieldset
    if fieldset.corpus is not None:
        return fieldset.corpus.user_can(user, action, **options)
    if action == P.DELETE:
        return is_creator(user, column) and can_access(
            user, fieldset, P.UPDATE, **options
        )
    if action in (P.CRUD, P.ALL) and not is_creator(user, column):
        return False
    return can_access(user, fieldset, action, **options)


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
        document__in=readable_rows(Document, user),
    )


def datacell_details(rows, user):
    """Standalone cells expose a non-null document, plus a source or metadata schema."""
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document

    manual = Q(extract__isnull=True) & (
        Q(column__fieldset__corpus__isnull=True)
        | Q(column__fieldset__corpus__in=readable_rows(Corpus, user))
    )
    return rows.filter(
        readable(rows.model, user),
        manual | Q(extract__in=extract_details(user)),
        document__in=readable_rows(Document, user),
    )


def extract_annotation_ids(user, extract_id, document_id):
    from opencontractserver.extracts.models import Datacell

    return Datacell.objects.filter(
        extract__in=extract_details(user).filter(pk=extract_id), document_id=document_id
    ).values_list("sources__id", flat=True)

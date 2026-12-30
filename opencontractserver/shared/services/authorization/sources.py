"""Source privacy is independent of access to the source's detail view."""

from django.contrib.auth.models import AnonymousUser
from django.db.models import Exists, OuterRef, Q

from opencontractserver.analyzer.models import Analysis
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.extracts.models import Datacell, Extract, Fieldset
from opencontractserver.types.enums import PermissionTypes as P

from .corpuses import covered_paths
from .ethical_walls import fence
from .roles import is_creator
from .standard import authorized_rows, can_access, readable, readable_rows


def visible_analyses_for(user, action=P.READ):
    return authorized_rows(Analysis, user, action)


def visible_extracts_for(user, action=P.READ):
    if getattr(user, "is_anonymous", True):
        return Extract.objects.none()
    return authorized_rows(Extract, user, action)


def source_details(rows, user, corpus_field, corpus_id=None):
    """Also require READ on the parent corpus when there is one."""
    corpuses = readable_rows(Corpus, user)
    parent = Q(**{f"{corpus_field}__in": corpuses})
    if corpus_id is not None:
        return rows.filter(parent, **{f"{corpus_field}_id": corpus_id})
    return rows.filter(parent | Q(**{f"{corpus_field}__isnull": True}))


def source_visible(user, action=P.READ):
    """Structural rows and row authors bypass the source gate, never the enclosing scope."""
    analyses = visible_analyses_for(user, action)
    extracts = visible_extracts_for(user, action)
    if action != P.READ:  # Nobody changes what they cannot open.
        analyses = source_details(analyses, user, "analyzed_corpus")
        extracts = source_details(extracts, user, "corpus")
    analysis = Q(created_by_analysis__isnull=True) | Q(created_by_analysis__in=analyses)
    extract = Q(created_by_extract__isnull=True) | Q(created_by_extract__in=extracts)
    allowed = Q(structural=True) | (analysis & extract)
    if getattr(user, "is_authenticated", False):
        allowed |= Q(creator=user)
    return allowed


def fieldsets(rows, user):
    """Extraction schemas have rights of their own. A metadata schema also needs its corpus."""
    return source_details(rows.filter(readable(rows.model, user)), user, "corpus")


def editable_fieldsets(user):
    """Extraction schemas that ``user`` may change. A corpus manages its metadata schema."""
    return authorized_rows(Fieldset, user, P.UPDATE).filter(corpus__isnull=True)


def columns(rows, user):
    """A schema supplies its columns, and a corpus its metadata fields."""
    return rows.filter(
        Q(fieldset__in=fieldsets(Fieldset.objects.all(), user))
        | Q(
            fieldset__corpus__in=readable_rows(Corpus, user),
            is_manual_entry=True,
        )
        | (Q(fieldset__corpus__isnull=True) & readable(rows.model, user))
    )


def can_change_column(user, column, action):
    """A metadata field changes with its corpus, a column of an extract with its schema.

    Deleting the latter deletes its values in every extract, so that is for the
    author, as long as they may still change the schema.
    """
    fieldset = column.fieldset
    if fieldset.corpus is not None:
        return fieldset.corpus.user_can(user, action)
    if action == P.DELETE:
        return is_creator(user, column) and can_access(user, fieldset, P.UPDATE)
    if action in (P.CRUD, P.ALL) and not is_creator(user, column):
        return False
    return can_access(user, fieldset, action)


def extract_details(user, corpus_id=None):
    """A readable parent alone cannot disclose private extract results."""
    return source_details(visible_extracts_for(user), user, "corpus", corpus_id)


def previewed_extracts():
    """Public extracts of public corpuses. A link preview names them.

    That is all of an extract that somebody sees without signing in.
    """
    visitor = AnonymousUser()
    return authorized_rows(Extract, visitor, P.READ).filter(
        corpus__in=readable_rows(Corpus, visitor)
    )


def analysis_details(user, corpus_id=None):
    return source_details(
        visible_analyses_for(user), user, "analyzed_corpus", corpus_id
    )


def analysis_rows(rows, user, *, corpus_id=None):
    """Rows expose their non-null document and the output of exactly one source."""
    return rows.filter(
        Q(analysis__in=analysis_details(user, corpus_id), extract__isnull=True)
        | Q(extract__in=extract_details(user, corpus_id), analysis__isnull=True),
        document__in=readable_rows(Document, user),
    )


def datacell_details(rows, user):
    """An extract supplies its cells, as far as the document itself can be read.

    A cell without an extract holds metadata. That belongs to the corpus of its schema
    and is read with it. Only one whose schema has no corpus rests on its own rights.
    """
    corpus = "column__fieldset__corpus"
    document = Q(document__in=readable_rows(Document, user))
    filed = covered_paths(user, OuterRef(f"{corpus}_id")).filter(
        document_id=OuterRef("document_id")
    )
    metadata = Q(**{f"{corpus}__in": readable_rows(Corpus, user)}) & (
        document | Exists(filed)
    )
    loose = Q(**{f"{corpus}__isnull": True}) & document & readable(rows.model, user)
    return rows.filter(
        (Q(extract__in=extract_details(user)) & document)
        | (Q(extract__isnull=True) & (metadata | loose)),
        fence(rows.model, user),
    )


def extract_annotation_ids(user, extract_id, document_id):
    """What the cells of an extract quote from a document, for whoever sees the cells."""
    cells = Datacell.objects.filter(extract_id=extract_id, document_id=document_id)
    return datacell_details(cells, user).values_list("sources__id", flat=True)

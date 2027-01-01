"""Source privacy is independent of access to the source's detail view."""

from typing import Any

from django.contrib.auth.models import AnonymousUser
from django.db.models import Exists, OuterRef, Q

from opencontractserver.analyzer.models import Analysis
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.shared.request_memo import request_memo
from opencontractserver.types.enums import PermissionTypes as P

from .actions import components
from .corpuses import active_paths, covered_paths
from .ethical_walls import fence, walled, walled_rows
from .roles import is_creator
from .standard import (
    authorized,
    authorized_rows,
    holds,
    readable,
    readable_rows,
)


def analyses_by_own_rights(user, action=P.READ):
    """Not asked here is their corpus, as ``analysis_details`` does."""
    return authorized_rows(Analysis, user, action)


def extracts_by_own_rights(user, action=P.READ):
    """Not asked here is their corpus, as ``extract_details`` does."""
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


def source_visible(user, action=P.READ, *, row=""):
    """Structural rows and row authors bypass the source gate, never the enclosing scope.

    What an extract quotes is in the name of whoever set the run off, such as with an
    upload, and that person may not be meant to see it. So authors have no say there.
    ``row`` is for a query about something else: the lookup that leads to the row.
    """
    analyses = analyses_by_own_rights(user, action)
    extracts = extracts_by_own_rights(user, action)
    if action != P.READ:  # Nobody changes what they cannot open.
        analyses = source_details(analyses, user, "analyzed_corpus")
        extracts = source_details(extracts, user, "corpus")

    def where(**lookups):
        return Q(**{f"{row}{lookup}": value for lookup, value in lookups.items()})

    analysis, extract = (
        where(**{f"{source}__isnull": True}) | where(**{f"{source}__in": rows})
        for source, rows in (
            ("created_by_analysis", analyses),
            ("created_by_extract", extracts),
        )
    )
    if getattr(user, "is_authenticated", False):
        analysis |= where(creator=user)
    return where(structural=True) | (analysis & extract)


def fieldsets(rows, user):
    """Extraction schemas have rights of their own. A metadata schema also needs its corpus."""
    return source_details(rows.filter(readable(rows.model, user)), user, "corpus")


def editable_fieldsets(user):
    """Extraction schemas that ``user`` may change. A corpus manages its metadata schema."""
    return authorized_rows(Fieldset, user, P.UPDATE).filter(corpus__isnull=True)


def editable_columns(user):
    """The columns of those schemas."""
    return Column.objects.filter(
        fence(Column, user, P.UPDATE), fieldset__in=editable_fieldsets(user)
    )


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
        return is_creator(user, column) and holds(user, fieldset, P.UPDATE)
    if action in (P.CRUD, P.ALL) and not is_creator(user, column):
        return False
    return holds(user, fieldset, action)


def changeable_columns(rows, user, action):
    """``can_change_column`` for ``rows`` that ``user`` can read, as a query."""
    schemas = authorized_rows(
        Fieldset, user, P.UPDATE if action == P.DELETE else action
    )
    of_a_schema = Q(fieldset__corpus__isnull=True, fieldset__in=schemas)
    if action in (P.DELETE, P.CRUD, P.ALL):
        of_a_schema &= Q(creator_id=user.pk)
    corpuses = authorized_rows(Corpus, user, action)
    return rows.filter(Q(fieldset__corpus__in=corpuses) | of_a_schema)


def extract_details(user, corpus_id=None):
    """A readable parent alone cannot disclose private extract results."""
    return source_details(extracts_by_own_rights(user), user, "corpus", corpus_id)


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
        analyses_by_own_rights(user), user, "analyzed_corpus", corpus_id
    )


def analysis_rows(rows, user, *, corpus_id=None):
    """Rows expose their non-null document and the output of exactly one source."""
    return rows.filter(
        Q(analysis__in=analysis_details(user, corpus_id), extract__isnull=True)
        | Q(extract__in=extract_details(user, corpus_id), analysis__isnull=True),
        fence(rows.model, user),
        document__in=readable_rows(Document, user),
    )


def unwalled_cells(user) -> Q:
    """Cells with no wall around them or their column, which goes along with a value."""
    return fence(Datacell, user) & ~Q(column__in=walled_rows(Column, user))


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
        unwalled_cells(user),
    )


def look_up_filed(cells) -> dict[tuple[Any, Any], bool]:
    """Whether the corpus of each metadata value still has its document, by the two IDs.

    For flags, so a request may remember it. The mutations ask again
    (``corpuses.py::document_record_error``).
    """
    memo = request_memo("metadata on filed documents")
    pairs = {
        (cell.document_id, cell.column.fieldset.corpus_id)
        for cell in cells
        if cell.extract_id is None and cell.column.fieldset.corpus_id is not None
    } - memo.keys()
    if pairs:
        documents, corpora = ({pair[side] for pair in pairs} for side in (0, 1))
        paths = active_paths(corpora).filter(document_id__in=documents)
        filed = set(paths.values_list("document_id", "corpus_id"))
        memo.update({pair: pair in filed for pair in pairs})
    return memo


def can_change_datacell(user, cell, action):
    """Correcting or approving a cell takes UPDATE on its extract, whoever ran that, and a
    metadata value changes with its corpus. Anything else takes rights on the cell itself.

    ``can`` asks for READ besides, and so for the document. A metadata value is read with
    its corpus, but changing it takes the document itself, and that the corpus has it.
    """
    if cell.extract is None:
        corpus = cell.column.fieldset.corpus
        if corpus is None:
            return holds(user, cell, action)
        return (
            corpus.user_can(user, action)
            and cell.document.user_can(user, P.READ)
            and not walled(user, cell.document, action)
            and look_up_filed([cell])[cell.document_id, corpus.pk]
        )
    wanted = components(action)
    if P.UPDATE in wanted and not cell.extract.user_can(user, P.UPDATE):
        return False
    return all(holds(user, cell, each) for each in wanted - {P.UPDATE})


def changeable_datacells(rows, user, action):
    """``can_change_datacell`` for ``rows`` that ``user`` can read, as a query."""
    corpus = "column__fieldset__corpus"
    for each in components(action):
        own = authorized(rows.model, user, each)
        with_extract = (
            Q(extract__in=authorized_rows(Extract, user, each))
            if each == P.UPDATE
            else Q(extract__isnull=False) & own
        )
        filed = active_paths(OuterRef(f"{corpus}_id")).filter(
            document_id=OuterRef("document_id")
        )
        with_corpus = Q(
            Exists(filed),
            extract__isnull=True,
            document__in=authorized_rows(Document, user, P.READ).filter(
                fence(Document, user, each)
            ),
            **{f"{corpus}__in": authorized_rows(Corpus, user, each)},
        )
        loose = Q(extract__isnull=True, **{f"{corpus}__isnull": True}) & own
        rows = rows.filter(with_extract | with_corpus | loose)
    return rows


def extract_annotation_ids(user, extract_id, document_id):
    """What the cells of an extract quote from a document, for whoever sees the cells."""
    cells = Datacell.objects.filter(extract_id=extract_id, document_id=document_id)
    return datacell_details(cells, user).values_list("sources__id", flat=True)

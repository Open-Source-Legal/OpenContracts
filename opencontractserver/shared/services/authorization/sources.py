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

from .corpuses import active_paths, covered_paths
from .ethical_walls import fence, walled_rows
from .rules import AUTHOR, OWN_RIGHTS, EachOf, For, Rule, Unwalled, Via, Without
from .standard import authorized_rows, readable, readable_rows

# Where a metadata value belongs.
_CORPUS_OF_CELL = "column__fieldset__corpus"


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


def source_visible(user, *, row=""):
    """Structural rows and row authors bypass the source gate, never the enclosing scope.

    What an extract quotes is in the name of whoever set the run off, such as with an
    upload, and that person may not be meant to see it. So authors have no say there.
    ``row`` is for a query about something else: the lookup that leads to the row.
    """
    analyses = analyses_by_own_rights(user)
    extracts = extracts_by_own_rights(user)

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


# A metadata field changes with its corpus, a column of an extract with its schema.
# Deleting the latter deletes its values in every extract, so that is for the author, as
# long as they may still change the schema.
_OF_A_SCHEMA = For(
    [P.DELETE],
    AUTHOR & Via("fieldset", P.UPDATE),
    For([P.CRUD, P.ALL], AUTHOR & Via("fieldset"), Via("fieldset")),
)
COLUMN_CHANGES = Via("fieldset__corpus") | (Without("fieldset__corpus") & _OF_A_SCHEMA)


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
    corpus = _CORPUS_OF_CELL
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


class _Filed(Rule):
    """A metadata value on a document that its corpus still has."""

    def where(self, model, user, action):
        filed = active_paths(OuterRef(f"{_CORPUS_OF_CELL}_id")).filter(
            document_id=OuterRef("document_id")
        )
        return Q(Exists(filed))

    def allows(self, user, row, action):
        pair = row.document_id, row.column.fieldset.corpus_id
        return look_up_filed([row]).get(pair, False)

    def facts(self):
        return frozenset({"document_id", "column_id"})

    def prepare(self, rows, user):
        look_up_filed(rows)


_WITHOUT_EXTRACT = Without("extract")

# Correcting or approving a cell takes UPDATE on its extract, whoever ran that. Anything
# else takes rights on the cell itself. A metadata value is read with its corpus and changes
# with it, but that takes READ on the document itself, and that the corpus has it.
CELL_CHANGES = EachOf(
    (~_WITHOUT_EXTRACT & For([P.UPDATE], Via("extract"), OWN_RIGHTS))
    | (
        _WITHOUT_EXTRACT
        & Via(_CORPUS_OF_CELL)
        & Via("document", P.READ)
        & Unwalled(document="document")
        & _Filed()
    )
    | (_WITHOUT_EXTRACT & Without(_CORPUS_OF_CELL) & OWN_RIGHTS)
)


def extract_annotation_ids(user, extract_id, document_id):
    """What the cells of an extract quote from a document, for whoever sees the cells."""
    cells = Datacell.objects.filter(extract_id=extract_id, document_id=document_id)
    return datacell_details(cells, user).values_list("sources__id", flat=True)

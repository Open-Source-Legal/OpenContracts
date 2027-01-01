"""Which annotations and relationships somebody sees, and where they may add some.

**READ is READ on the corpus, for what is on a document that is current there, or READ on
the document itself.** Results of a private analysis or extract also need that
(``sources.source_visible``). The rule is written here once for each way to ask:

* ``corpus_rows``: everything in one corpus. ``rows_in_corpus`` is the same for a choice of
  its documents. Search starts there too (``retrieval.py``);
* ``document_rows``: one document, that the caller has checked;
* ``browse``: every corpus at once, one row at a time.

``annotation_rights.py`` answers for a row in hand, and ``notes.py`` for notes.
"""

from django.db.models import Count, Exists, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce

from opencontractserver.annotations.models import Annotation
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.shared.QuerySets import is_live
from opencontractserver.types.enums import AnnotationFilterMode
from opencontractserver.types.enums import PermissionTypes as P

from . import ethical_walls, refused, went_without
from .corpuses import (
    active_paths,
    covered_by_row_corpus,
    documents_in_corpus,
    reachable_paths,
    shown_in,
    without_deleted_documents,
)
from .sources import analyses_by_own_rights, analysis_details, source_visible
from .standard import authorized_rows, readable_rows


def creation_paths(user, corpus_pk):
    """Annotation creation requires independent document READ and corpus READ + CREATE."""
    if not getattr(user, "is_authenticated", False):
        return DocumentPath.objects.none()
    return active_paths(corpus_pk).filter(
        document__in=readable_rows(Document, user),
        corpus__in=authorized_rows(Corpus, user, P.CREATE),
    )


def copies_outside(allowed: Q):
    """Of a row that all copies of a document share: the copies not in ``allowed``."""
    return Document.objects.filter(
        structural_annotation_set_id=OuterRef("structural_set_id")
    ).exclude(allowed)


def _about(document) -> Q:
    """Rows on ``document``, and on the parser output it shares with its copies."""
    rows = Q(document_id=document.pk)
    if document.structural_annotation_set_id is not None:
        rows |= Q(
            document__isnull=True,
            structural=True,
            structural_set_id=document.structural_annotation_set_id,
        )
    return rows


def valid_endpoints(user, document, corpus, ids):
    """A relationship may link visible annotations in its own document scope."""
    if document is None or corpus is None:
        return False
    ids = set(ids)
    visible = Annotation.objects.visible_to_user(user).filter(
        _about(document), shown_in(corpus.pk), pk__in=ids
    )
    if visible.count() == len(ids):
        return True
    went_without(user, Annotation, ids)
    return False


def creation_parents(
    user,
    corpus_pk: int | str,
    document_pk: int | str,
):
    """Load both authorized parents in one query, without document fan-outs.

    A refusal is recorded on the document, whichever of the two is the reason.
    """
    try:
        path = (
            creation_paths(user, corpus_pk)
            .filter(document_id=document_pk)
            .select_related("document", "corpus")
            .first()
        )
    except (ValueError, TypeError, OverflowError):
        return None
    if path is None:
        filed = active_paths(corpus_pk).values("document_id")
        among = Document.objects.filter(pk__in=filed)
        refused(user, Document, P.CREATE, pk=document_pk, among=among)
        went_without(user, Document, [document_pk])
        went_without(user, Corpus, [corpus_pk])
        return None
    return path.document, path.corpus


def document_rows(
    model, document, corpus_id, user, *, structural=None, analysis_id=None
):
    """Scope annotations and relationships to one document and its structural set."""
    if ethical_walls.walled(user, document, P.READ):
        return model.objects.none()
    if corpus_id is None:
        scope = Q(corpus__isnull=True) | Q(corpus__in=readable_rows(Corpus, user))
        scope &= Q(structural=True)
    else:
        scope = shown_in(corpus_id)
    rows = model.objects.filter(
        _about(document), scope, source_visible(user), ethical_walls.fence(model, user)
    )
    if structural is not None:
        rows = rows.filter(structural=structural)
    if not analysis_id:
        return rows.filter(analysis__isnull=True)
    return rows.filter(analysis__in=analyses_by_own_rights(user).filter(pk=analysis_id))


def on_documents(documents) -> Q:
    """Rows on ``documents``, and the parser output that these share with their copies."""
    parsed = documents.filter(structural_annotation_set__isnull=False)
    return Q(document__in=documents) | Q(
        document__isnull=True,
        structural=True,
        structural_set_id__in=parsed.values("structural_annotation_set_id"),
    )


def rows_in_corpus(model, user, corpus_id, documents):
    """What is on ``documents`` in this corpus. The caller has checked the documents."""
    return model.objects.filter(
        on_documents(documents),
        shown_in(corpus_id),
        source_visible(user),
        ethical_walls.fence(model, user),
    )


def corpus_rows(model, user, corpus_id):
    """What is on the live documents of this corpus, for whoever can read it."""
    documents = documents_in_corpus(Document.objects.all(), user, corpus_id)
    return rows_in_corpus(model, user, corpus_id, documents)


def _attached(user, corpus_id):
    """What ``user`` sees in a corpus of the annotations on one of its documents.

    A row that a person made outside of any corpus takes READ on the document itself.
    """
    return Annotation.objects.filter(
        ethical_walls.scope_fence(user, document="document"),
        shown_in(corpus_id)
        | Q(
            corpus__isnull=True,
            document__in=readable_rows(Document, user),
        ),
        source_visible(user),
        ethical_walls.fence(Annotation, user),
    )


def attached_corpus_annotations(user, corpus_id):
    """For the badges of a corpus that ``user`` can read. See ``attached_count`` to count."""
    return _attached(user, corpus_id).filter(
        is_live("document__path_records__"),
        document__path_records__corpus_id=corpus_id,
    )


def attached_count(user):
    """How many ``attached_corpus_annotations`` each corpus of a queryset has.

    Counted for one document at a time. When the tables were joined, PostgreSQL walked
    the annotations of all corpuses for each corpus, even for one that has none.
    """
    on_document = _count(
        _attached(user, OuterRef(OuterRef("pk"))).filter(document=OuterRef("pk")),
        Count("pk"),
    )
    paths = DocumentPath.objects.live(corpus_id=OuterRef(OuterRef("pk")))
    documents = Document.objects.filter(pk__in=paths.values("document_id"))
    return _count(documents, Sum(on_document))


def _count(rows, total):
    """``total`` of all ``rows`` as a subquery, and 0 when there are none."""
    # Without a group of its own, Django groups by the primary key.
    grouped = rows.order_by().annotate(_all=Value(1)).values("_all")
    return Coalesce(Subquery(grouped.annotate(_total=total).values("_total")), 0)


def count_attached(user, corpus_pk) -> int:
    """``attached_count`` of one corpus."""
    corpus = Corpus.objects.without_tree_fields().filter(pk=corpus_pk)
    return corpus.annotate(_n=attached_count(user)).values_list("_n", flat=True).get()


def shared_structure(user):
    """Parser output that all copies of a document share, where one can be read."""
    copies = readable_rows(Document, user).filter(
        structural_annotation_set_id=OuterRef("structural_set_id")
    )
    return Q(document__isnull=True, structural=True) & Exists(copies)


def structure_in_a_corpus(user):
    """Parser output that belongs to no corpus, on a document in a readable one.

    It has the rights of its document, and those can come from the corpus.
    """
    paths = reachable_paths(user)
    sets = paths.filter(document__structural_annotation_set__isnull=False)
    # Not correlated, so that a count over all annotations looks this up once.
    return Q(structural=True, corpus__isnull=True) & (
        Q(document_id__in=paths.values("document_id"))
        | Q(
            document__isnull=True,
            structural_set_id__in=sets.values("document__structural_annotation_set_id"),
        )
    )


def _readable(model, user, field):
    """The row that ``field`` leads to is readable. Asked for each row (``EXISTS``), so a
    list has every row once without DISTINCT, and one row costs one lookup."""
    return Q(Exists(readable_rows(model, user).filter(pk=OuterRef(f"{field}_id"))))


def _document_open(user):
    """READ on the document, or on the row's corpus while that has the document.

    The latter comes first. It takes a look at the index for each row, and the other one
    a list of all documents that ``user`` can read.
    """
    return covered_by_row_corpus(user) | _readable(Document, user, "document")


def _corpus_open(user):
    return Q(corpus__isnull=True) | _readable(Corpus, user, "corpus")


def readable_parents(user):
    """Both the document and the corpus of the row, if it has one, are open to ``user``."""
    return _document_open(user) & _corpus_open(user)


def browse(rows, user):
    """Annotations or relationships of all corpuses, and of none.

    Parser output comes first: a row shows at once whether it is some, and the database
    then does not look up the rest.
    """
    parsed = shared_structure(user) | structure_in_a_corpus(user)
    return without_deleted_documents(rows).filter(
        (parsed | _document_open(user)) & _corpus_open(user), source_visible(user)
    )


def browse_annotations(rows, user):
    """Visitors get parser output only, as long as they do not ask in a corpus."""
    shown = browse(rows, user)
    if getattr(user, "is_authenticated", False):
        return shown
    return shown.filter(structural=True)


def export_rows(model, user, corpus_id, analysis_ids, mode):
    """Select labels and their rows from the same live, source-visible scope."""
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

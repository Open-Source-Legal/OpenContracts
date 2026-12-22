"""What becomes public with a corpus, and what goes back when it is closed.

``Corpus.save`` closes a corpus by these rules wherever the change comes from.
It opens the documents only. ``publish`` opens the rest.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet

from opencontractserver.constants.corpus_lifecycle import PUBLISH_BATCH_SIZE
from opencontractserver.shared.services.base import BaseService
from opencontractserver.types.enums import PermissionTypes

if TYPE_CHECKING:
    from opencontractserver.corpuses.models import Corpus

logger = logging.getLogger(__name__)


class CorpusVisibilityService(BaseService):
    """Publication of a corpus and the rows that belong to it."""

    PUBLISH_DENIED = "You don't have permission to publish documents in this corpus."

    @classmethod
    def publish_error(cls, user: Any, corpus: Corpus, *, request: Any = None) -> str:
        """Return ``""`` when ``user`` may make a document in ``corpus`` public.

        Publishing one document takes the right that publishing the corpus
        takes. In a public corpus its documents are public already.
        """
        if corpus.is_public:
            return ""
        return cls.require_permission(
            corpus,
            user,
            PermissionTypes.PERMISSION,
            request=request,
            error_message=cls.PUBLISH_DENIED,
        )

    @classmethod
    def publish(cls, corpus_id: int | str, publisher_id: int | None = None) -> None:
        """Make a corpus public together with what its publisher made for it.

        Publishing decides for the publisher's own rows. Another member's
        extract, analysis, fieldset, analyzer or label set keeps the
        visibility it has. ``publisher_id`` defaults to the corpus creator.

        Cells and annotations can be very many, so they change first, while
        the corpus row is free. Their flag shows nobody anything as long as
        their corpus, extract or analysis is closed. Those open together, in
        one short transaction.
        """
        from opencontractserver.analyzer.models import Analysis, Analyzer
        from opencontractserver.annotations.models import (
            Annotation,
            AnnotationLabel,
            LabelSet,
            Relationship,
        )
        from opencontractserver.corpuses.models import Corpus
        from opencontractserver.documents.models import DocumentAnalysisRow
        from opencontractserver.extracts.models import Datacell, Extract, Fieldset

        corpus = Corpus.objects.get(pk=corpus_id)
        was_public = corpus.is_public
        owner = {"creator_id": publisher_id or corpus.creator_id}
        extracts = Extract.objects.filter(corpus=corpus, **owner)
        analyses = Analysis.objects.filter(analyzed_corpus=corpus, **owner)
        contents = (
            Datacell.objects.filter(extract__in=extracts),
            DocumentAnalysisRow.objects.filter(
                Q(analysis__in=analyses) | Q(extract__in=extracts)
            ),
            *(
                model.objects.filter(
                    Q(created_by_analysis__isnull=True)
                    | Q(created_by_analysis__in=analyses),
                    Q(created_by_extract__isnull=True)
                    | Q(created_by_extract__in=extracts),
                    corpus=corpus,
                )
                for model in (Annotation, Relationship)
            ),
        )
        with cls._opened(contents), transaction.atomic():
            corpus = Corpus.objects.select_for_update().get(pk=corpus_id)
            if was_public and not corpus.is_public:
                raise ValidationError("The corpus was made private meanwhile.")
            corpus.is_public = True
            corpus.backend_lock = False
            # ``Corpus.save`` checks and publishes the documents.
            corpus.save(update_fields=["is_public", "backend_lock", "modified"])

            label_sets = LabelSet.objects.filter(pk=corpus.label_set_id, **owner)
            for rows in (
                extracts,
                analyses,
                label_sets,
                Fieldset.objects.filter(extracts__in=extracts, **owner),
                Analyzer.objects.filter(
                    Q(analysis__in=analyses) | Q(corpusaction__corpus=corpus), **owner
                ),
                AnnotationLabel.objects.filter(
                    included_in_labelset__in=label_sets
                ).exclude(included_in_labelset__in=LabelSet.objects.exclude(**owner)),
            ):
                # The subquery keeps UPDATE valid for filters that join.
                rows.model.objects.filter(
                    pk__in=rows.values_list("pk", flat=True)
                ).update(is_public=True)
        logger.info("Published corpus %s", corpus_id)

    @staticmethod
    @contextmanager
    def _opened(contents: Iterable[Any]) -> Iterator[None]:
        """Set the public flag of these rows, and take it back if the body fails."""
        changed = []
        try:
            for rows in contents:
                ids = list(rows.filter(is_public=False).values_list("pk", flat=True))
                for start in range(0, len(ids), PUBLISH_BATCH_SIZE):
                    batch = ids[start : start + PUBLISH_BATCH_SIZE]
                    changed.append(rows.model.objects.filter(pk__in=batch))
                    changed[-1].update(is_public=True)
            yield
        except Exception:
            for rows in changed:
                rows.update(is_public=False)
            raise

    @classmethod
    def rows_to_close(cls, corpus: Corpus) -> list[QuerySet]:
        """Rows that are public although ``corpus`` no longer makes them so.

        In a public corpus that is its trash. In a private one it is every
        document version, the trash, extracts and analyses. Label sets,
        fieldsets and analyzers are left out because other corpuses can use
        them. Annotations and relationships are left out because no access rule
        reads their flag, and a request could take minutes to rewrite them.
        """
        from opencontractserver.analyzer.models import Analysis
        from opencontractserver.documents.models import (
            DocumentAnalysisRow,
            DocumentPath,
        )
        from opencontractserver.extracts.models import Datacell, Extract

        paths = DocumentPath.objects.filter(corpus=corpus)
        if corpus.is_public:
            trash = paths.filter(is_current=True, is_deleted=True)
            return [cls.documents_to_close(trash.values("document_id"))]
        return [
            cls.documents_to_close(paths.values("document_id")),
            Extract.objects.filter(corpus=corpus, is_public=True),
            Analysis.objects.filter(analyzed_corpus=corpus, is_public=True),
            Datacell.objects.filter(extract__corpus=corpus, is_public=True),
            DocumentAnalysisRow.objects.filter(
                Q(analysis__analyzed_corpus=corpus) | Q(extract__corpus=corpus),
                is_public=True,
            ),
        ]

    @classmethod
    def retract(cls, corpus: Corpus) -> None:
        """Take back the public flag of everything in ``rows_to_close``."""
        for rows in cls.rows_to_close(corpus):
            rows.update(is_public=False)

    @classmethod
    def retract_documents(cls, document_ids: Iterable[int]) -> None:
        """Take back the public flag of everything in ``documents_to_close``."""
        cls.documents_to_close(document_ids).update(is_public=False)

    @classmethod
    def documents_to_close(cls, document_ids: Iterable[int] | QuerySet) -> QuerySet:
        """Public documents, with their earlier versions, that no public corpus shows."""
        from opencontractserver.documents.models import Document, DocumentPath

        shown = DocumentPath.objects.filter(
            corpus__is_public=True,
            is_current=True,
            is_deleted=False,
            document__version_tree_id=OuterRef("version_tree_id"),
        )
        trees = Document.objects.filter(pk__in=document_ids).values("version_tree_id")
        return Document.objects.filter(
            version_tree_id__in=trees, is_public=True
        ).exclude(Exists(shown))

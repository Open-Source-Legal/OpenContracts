"""What becomes public with a corpus, and what goes back when it is closed.

``Corpus.save`` calls this module on every visibility change, so the admin
site, commands and services all follow the same rules.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from django.db.models import Exists, OuterRef, Q, QuerySet

from opencontractserver.shared.services.base import BaseService

if TYPE_CHECKING:
    from opencontractserver.corpuses.models import Corpus


class CorpusVisibilityService(BaseService):
    """Publication of a corpus and the rows that belong to it."""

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

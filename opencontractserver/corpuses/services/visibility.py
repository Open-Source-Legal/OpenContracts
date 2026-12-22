"""What becomes public with a corpus, and what goes back when it is closed.

``Corpus.save`` calls this module on every visibility change, so the admin
site, commands and services all follow the same rules.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from django.db.models import Exists, OuterRef, Q

from opencontractserver.shared.services.base import BaseService

if TYPE_CHECKING:
    from opencontractserver.corpuses.models import Corpus


class CorpusVisibilityService(BaseService):
    """Publication of a corpus and the rows that belong to it."""

    @classmethod
    def retract(cls, corpus: Corpus) -> int:
        """Take back the public flag of everything that belongs to a closed corpus.

        Covers the document versions and trash that were public with it. Label
        sets, fieldsets and analyzers stay as they are: they are definitions
        that other corpuses can use. Returns the number of rows changed.
        """
        from opencontractserver.analyzer.models import Analysis
        from opencontractserver.annotations.models import Annotation, Relationship
        from opencontractserver.documents.models import (
            DocumentAnalysisRow,
            DocumentPath,
        )
        from opencontractserver.extracts.models import Datacell, Extract

        changed = cls.retract_documents(
            DocumentPath.objects.filter(corpus=corpus).values_list(
                "document_id", flat=True
            )
        )
        for model, scope in (
            (Extract, Q(corpus=corpus)),
            (Analysis, Q(analyzed_corpus=corpus)),
            (Datacell, Q(extract__corpus=corpus)),
            (
                DocumentAnalysisRow,
                Q(analysis__analyzed_corpus=corpus) | Q(extract__corpus=corpus),
            ),
            (Annotation, Q(corpus=corpus)),
            (Relationship, Q(corpus=corpus)),
        ):
            rows = model.objects.filter(scope, is_public=True)
            changed += model.objects.filter(
                pk__in=rows.values_list("pk", flat=True)
            ).update(is_public=False)
        return changed

    @classmethod
    def retract_documents(cls, document_ids: Iterable[int]) -> int:
        """Clear the public flag of documents that no public corpus shows.

        A document's earlier versions go with it. Returns the number changed.
        """
        from opencontractserver.documents.models import Document, DocumentPath

        shown = DocumentPath.objects.filter(
            corpus__is_public=True,
            is_current=True,
            is_deleted=False,
            document__version_tree_id=OuterRef("version_tree_id"),
        )
        trees = Document.objects.filter(pk__in=document_ids).values("version_tree_id")
        return (
            Document.objects.filter(version_tree_id__in=trees, is_public=True)
            .exclude(Exists(shown))
            .update(is_public=False)
        )

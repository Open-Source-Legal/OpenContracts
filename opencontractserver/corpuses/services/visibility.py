"""What becomes public with a corpus, and what goes back when it is closed.

``Corpus.save`` closes a corpus by these rules wherever the change comes from.
It opens the documents only. ``publish`` opens the rest.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet

from opencontractserver.annotations.services.label_service import LabelService
from opencontractserver.constants.corpus_lifecycle import PUBLISH_BATCH_SIZE
from opencontractserver.shared.access_events import set_public
from opencontractserver.shared.services.authorization.corpuses import active_paths
from opencontractserver.shared.services.authorization.other_rules import also_decides
from opencontractserver.shared.services.base import BaseService
from opencontractserver.types.enums import PermissionTypes

if TYPE_CHECKING:
    from opencontractserver.annotations.models import LabelSet
    from opencontractserver.corpuses.models import Corpus

logger = logging.getLogger(__name__)


class CorpusVisibilityService(BaseService):
    """Publication of a corpus and the rows that belong to it."""

    PUBLISH_DENIED = "You don't have permission to publish documents in this corpus."
    PRIVATE_LABELS = (
        "A public corpus shows its label set to everyone, and you may not edit this "
        "private one. Choose another label set."
    )
    PUBLICATION_BLOCKED = (
        "Cannot publish this corpus. Remove or copy documents shared with another "
        "owner's private corpus before publishing."
    )

    @classmethod
    def publish_error(cls, user: Any, corpus: Corpus) -> str:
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
            error_message=cls.PUBLISH_DENIED,
        )

    @classmethod
    def check_publication(cls, corpus, *, lock=False):
        """Preflight before enqueue, then repeat under locks at the public transition."""
        from opencontractserver.documents.models import Document, DocumentPath

        ids = active_paths(corpus.pk).values("document_id")
        if lock:
            # The caller holds the corpus row. Lock shared records in a stable order
            # before examining other memberships or changing any document flag.
            ids = list(
                Document.objects.select_for_update()
                .filter(pk__in=ids)
                .order_by("pk")
                .values_list("pk", flat=True)
            )
        if (
            DocumentPath.objects.live(document_id__in=ids, corpus__is_public=False)
            .exclude(corpus_id=corpus.pk)
            .exclude(corpus__creator_id=corpus.creator_id)
            .exists()
        ):
            raise ValidationError(
                cls.PUBLICATION_BLOCKED, code="shared_private_document"
            )
        return ids

    @classmethod
    def label_set_error(
        cls,
        user: Any,
        corpus: Corpus,
        label_set: LabelSet | None,
    ) -> str:
        """Return ``""`` when ``user`` may have ``corpus`` show ``label_set``.

        For a corpus that is public or about to be, because it shows its label
        set to everyone (``authorization/standard.py``). The set that a public
        corpus shows already is no question any more.
        """
        shown = corpus.label_set if corpus.is_public else None
        if (
            label_set is None
            or label_set == shown
            or LabelService.can_show(user, corpus, label_set)
        ):
            return ""
        cls.refused(user, label_set, PermissionTypes.UPDATE)
        return cls.PRIVATE_LABELS

    @classmethod
    def publish(cls, corpus_id: int | str, publisher_id: int | None = None) -> None:
        """Make a corpus public together with what its publisher made for it.

        Publishing decides for the publisher's own rows. Another member's
        extract, analysis, fieldset or analyzer keeps the visibility it has.
        The label set needs no flag: a public corpus shows it
        (``authorization/standard.py``).

        This runs some time after the request, so the publisher's right is
        checked again. Without a ``publisher_id`` the site administration
        publishes, for the corpus creator and with nobody's rights to check.

        Cells and annotations can be very many, so they change first, while
        the corpus row is free. Their flag shows nobody anything as long as
        their corpus, extract or analysis is closed. Those open together, in
        one short transaction.
        """
        from opencontractserver.analyzer.models import Analysis, Analyzer
        from opencontractserver.annotations.models import Annotation, Relationship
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
            if publisher_id is not None:
                cls.check_publisher(corpus, publisher_id)
            corpus.is_public = True
            corpus.backend_lock = False
            # ``Corpus.save`` checks and publishes the documents.
            corpus.save(update_fields=["is_public", "backend_lock", "modified"])

            for rows in (
                extracts,
                analyses,
                Fieldset.objects.filter(extracts__in=extracts, **owner),
                Analyzer.objects.filter(
                    Q(analysis__in=analyses) | Q(corpusaction__corpus=corpus), **owner
                ),
            ):
                set_public(rows, True)
        cls.log_action("Published", corpus, publisher_id)

    @classmethod
    def publish_documents(cls, corpus_id: int | str, publisher_id: int) -> None:
        """Make a private corpus public with its documents, and nothing else.

        For a job that publishes texts, such as an authority. Nobody asked it
        to open the extracts or analyses that the publisher keeps in the corpus.
        """
        from opencontractserver.corpuses.models import Corpus

        with transaction.atomic():
            corpus = Corpus.objects.select_for_update().get(pk=corpus_id)
            if corpus.is_public:
                return
            cls.check_publisher(corpus, publisher_id)
            corpus.is_public = True
            corpus.save(update_fields=["is_public", "modified"])

    @classmethod
    def check_publisher(cls, corpus: Corpus, publisher_id: int) -> None:
        """Refuse a publisher who may not publish, or not any more.

        Whoever publishes calls it with ``corpus`` locked. Replacing a grant or
        choosing another label set then waits for the outcome. A job that fills
        a corpus before it publishes it also asks before it starts.
        """
        users = get_user_model().objects
        publisher = users.filter(pk=publisher_id, is_active=True).first()
        if publisher is None:
            raise PermissionDenied(cls.PUBLISH_DENIED)
        if cls.require_permission(corpus, publisher, PermissionTypes.PERMISSION):
            raise PermissionDenied(cls.PUBLISH_DENIED)
        error = cls.label_set_error(publisher, corpus, corpus.label_set)
        if error:
            raise PermissionDenied(error)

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
        """Take back the public flag of everything in ``rows_to_close``.

        Extracts and analyses can be opened by themselves, so each leaves an entry in the
        audit trail. The rest goes with them or with the corpus.
        """
        for rows in cls.rows_to_close(corpus):
            if rows.model._meta.model_name in ("extract", "analysis"):
                set_public(rows, False)
            else:
                rows.update(is_public=False)

    @classmethod
    def retract_documents(cls, document_ids: Iterable[int]) -> None:
        """Take back the public flag of everything in ``documents_to_close``."""
        cls.documents_to_close(document_ids).update(is_public=False)

    @classmethod
    def documents_to_close(cls, document_ids: Iterable[int] | QuerySet) -> QuerySet:
        """Public documents, with their earlier versions, that no public corpus shows."""
        from opencontractserver.documents.models import Document, DocumentPath

        shown = DocumentPath.objects.live(
            corpus__is_public=True,
            document__version_tree_id=OuterRef("version_tree_id"),
        )
        trees = Document.objects.filter(pk__in=document_ids).values("version_tree_id")
        return Document.objects.filter(
            version_tree_id__in=trees, is_public=True
        ).exclude(Exists(shown))


also_decides(
    "corpuses.Corpus",
    "publish documents in it",
    "corpuses/services/visibility.py::publish_error",
    lambda user, corpus: CorpusVisibilityService.user_has(
        corpus, user, PermissionTypes.UPDATE
    )
    and not CorpusVisibilityService.publish_error(user, corpus),
)

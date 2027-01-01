from __future__ import annotations

import logging
from typing import TypedDict

from django.contrib.auth import get_user_model
from django.db import transaction

from opencontractserver.analyzer.models import Analysis
from opencontractserver.analyzer.services import AnalysisLifecycleService
from opencontractserver.annotations.models import Annotation, AnnotationLabel
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services.visibility import CorpusVisibilityService
from opencontractserver.shared.access_events import record_publication

logger = logging.getLogger(__name__)


class MakePublicReturnType(TypedDict):
    message: str
    ok: bool


def make_analysis_public(
    analysis_id: int | str, publisher_id: int | None = None
) -> MakePublicReturnType:
    """
    Given an analysis ID, make it and its annotations public. If you do this on a
    Corpus that is not itself public, the underlying docs and corpus (and thus
    the analysis itself) can only be seen by those who have at least read permission to the
    Corpus. In current iteration of OC (Sept 22), that basically means only admins
    and the person who created it will see the annotations. Long story short, MAKE
    THE CORPUS PUBLIC TOO USING A SEPARATE CALL.

    This runs some time after the request, so the publisher's right is checked again.
    Without a ``publisher_id`` the system publishes, with nobody's rights to check.
    """

    ok = False

    try:
        if publisher_id is not None:
            users = get_user_model().objects
            publisher = users.filter(pk=publisher_id, is_active=True).first()
            allowed = AnalysisLifecycleService.publishable(publisher, analysis_id)
            if not allowed.ok:
                return {"message": f"ERROR - {allowed.error}", "ok": False}

        # Lock the analysis as this can take a long time depending on the number of
        # documents and annotations to change permissions for.
        with transaction.atomic():
            # The row lock makes a second task wait, and then find it public.
            analysis = Analysis.objects.select_for_update().get(id=analysis_id)

            # Validate prerequisites BEFORE mutating any state. Without this guard,
            # an analysis with no ``analyzed_corpus`` would be persisted as
            # ``is_public=True`` on the early-return path below, leaving the row
            # mutated while the caller sees ``ok=False`` — a silent inconsistency.
            corpus = analysis.analyzed_corpus
            if corpus is None:
                return {
                    "message": "ERROR - Analysis has no analyzed_corpus",
                    "ok": False,
                }

            opened = not analysis.is_public
            analysis.is_public = True
            analysis.backend_lock = True
            analysis.save(update_fields=["is_public", "backend_lock", "modified"])
            if opened:
                record_publication(analysis)

        # Bulk update the analyzers labels
        labels = AnnotationLabel.objects.filter(analyzer=analysis.analyzer)
        for label in labels:
            label.is_public = True
        AnnotationLabel.objects.bulk_update(labels, ["is_public"], batch_size=100)

        # Bulk update actual annotations
        analyzer_annotations = corpus.annotations.filter(analysis_id=analysis_id)
        for annotation in analyzer_annotations:
            # logger.info(f"Make annotation public: {annotation}")
            annotation.is_public = True
        Annotation.objects.bulk_update(
            analyzer_annotations, ["is_public"], batch_size=100
        )

        with transaction.atomic():
            analysis.backend_lock = False
            analysis.save(update_fields=["backend_lock", "modified"])

        analysis.refresh_from_db()

        message = "SUCCESS - Analysis is Public"
        ok = True

    except Exception as e:
        message = f"ERROR - Could not make analysis public due to unexpected error: {e}"

    return {"message": message, "ok": ok}


def make_corpus_public(
    corpus_id: int | str, publisher_id: int | None = None
) -> MakePublicReturnType:
    """Publish a corpus and report the outcome in the shape the task returns."""
    try:
        CorpusVisibilityService.publish(corpus_id, publisher_id)
    except Exception as e:
        message = f"ERROR - Could not make public due to unexpected error: {e}"
        logger.error(message, exc_info=True)
        # The request that queued this holds the lock until the outcome is known.
        Corpus.objects.filter(pk=corpus_id).update(backend_lock=False)
        return {"message": message, "ok": False}
    return {
        "message": "SUCCESS - Corpus and related objects are now public",
        "ok": True,
    }

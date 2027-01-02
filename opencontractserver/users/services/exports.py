"""Exports of a corpus: starting one, and the requester and scope of its queued stages."""

import logging
from typing import Any, NamedTuple

from celery import chain, chord, group
from django.conf import settings
from django.utils import timezone

from opencontractserver.analyzer.models import Analysis
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services.corpus_documents import CorpusDocumentService
from opencontractserver.documents.models import Document
from opencontractserver.shared.services import BaseService, ServiceResult
from opencontractserver.shared.services.authorization import went_without
from opencontractserver.shared.services.authorization.corpuses import readable_paths
from opencontractserver.shared.services.authorization.sources import analysis_details
from opencontractserver.types.enums import (
    AnnotationFilterMode,
    ExportType,
    PermissionTypes,
)
from opencontractserver.users.models import UserExport
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

logger = logging.getLogger(__name__)


class NewExport(NamedTuple):
    """An export, and whether its stages are queued: nothing makes some of the formats."""

    export: UserExport
    is_queued: bool


class UserExportService(BaseService):
    @staticmethod
    def _check_usage_cap(user: Any) -> None:
        if user.is_usage_capped and not settings.USAGE_CAPPED_USER_CAN_EXPORT_CORPUS:
            raise PermissionError(
                "By default, new users cannot create exports. Please contact the admin to "
                "authorize your account."
            )

    @classmethod
    def start(
        cls,
        user: Any,
        corpus_pk: Any,
        *,
        export_format: str,
        post_processors: list[str],
        input_kwargs: dict[str, Any],
        analysis_pks: list[int],
        annotation_filter_mode: str = AnnotationFilterMode.CORPUS_LABELSET_ONLY.value,
        include_conversations: bool = False,
        include_action_trail: bool = False,
    ) -> ServiceResult[NewExport]:
        """Queue an export of what ``user`` can read in a corpus. That takes READ.

        With ``analysis_pks`` it has the annotations and labels of those analyses. The ones
        that ``user`` cannot read are left out.

        Raises ``PermissionError`` if an account with a usage cap may not export here.
        """
        cls._check_usage_cap(user)
        started = timezone.now()
        date_str = started.strftime("%m/%d/%Y, %H:%M:%S")
        corpus = cls.get_or_none(Corpus, corpus_pk, user)
        if corpus is None:
            return ServiceResult.failure("Corpus not found")

        # Only OPEN_CONTRACTS packaging runs post-processors. Refuse rather
        # than drop them: one may be there to redact the documents.
        if export_format != ExportType.OPEN_CONTRACTS.value and (
            corpus.post_processors or post_processors
        ):
            reason = (
                "This corpus has post-processors configured"
                if corpus.post_processors
                else "This export requests post-processors"
            )
            return ServiceResult.failure(
                f"{reason}, which only the OpenContracts format runs."
            )

        export = UserExport.objects.create(
            creator=user,
            name=f"Export Corpus PK {corpus_pk} on {date_str}",
            started=started,
            format=export_format,
            backend_lock=True,
            post_processors=post_processors,
            input_kwargs=input_kwargs,
        )
        logger.info(f"Export created: {export}")
        set_permissions_for_obj_to_user(user, export, [PermissionTypes.CRUD])

        readable: list[int] = []
        if named := set(analysis_pks):
            analyses = analysis_details(user, corpus.pk).filter(pk__in=named)
            readable = list(analyses.values_list("pk", flat=True))
            went_without(user, Analysis, named - set(readable))

        # TODO(#816): refactor export path to use collect_corpus_objects
        # Collect the readable doc_ids in the corpus via DocumentPath
        paths = readable_paths(user, corpus_pk)
        doc_ids = list(paths.values_list("document_id", flat=True))
        logger.info(f"Doc ids: {doc_ids}")

        is_queued = cls._queue(
            export,
            corpus_pk,
            doc_ids,
            readable or None,
            annotation_filter_mode,
            include_conversations=include_conversations,
            include_action_trail=include_action_trail,
        )
        return ServiceResult.success(NewExport(export, is_queued))

    @staticmethod
    def _queue(
        export: UserExport,
        corpus_pk: Any,
        doc_ids: list[int],
        analysis_pks: list[int] | None,
        annotation_filter_mode: str,
        *,
        include_conversations: bool,
        include_action_trail: bool,
    ) -> bool:
        """Queue the stages that the format of ``export`` takes, if it has any."""
        from opencontractserver.tasks import (
            build_label_lookups_task,
            burn_doc_annotations,
            package_annotated_docs,
        )
        from opencontractserver.tasks.doc_tasks import convert_doc_to_funsd
        from opencontractserver.tasks.export_tasks import (
            on_demand_post_processors,
            package_funsd_exports,
        )
        from opencontractserver.tasks.export_tasks_v2 import package_corpus_export_v2

        # Label lookups -> burn doc annotations -> package -> optional post-proc
        if export.format == ExportType.OPEN_CONTRACTS.value:
            chain(
                build_label_lookups_task.si(
                    corpus_pk,
                    analysis_pks,
                    annotation_filter_mode,
                    export_id=export.pk,
                ),
                chain(
                    chord(
                        group(
                            burn_doc_annotations.s(
                                doc_id,
                                corpus_pk,
                                analysis_pks,
                                annotation_filter_mode,
                                export_id=export.pk,
                            )
                            for doc_id in doc_ids
                        ),
                        package_annotated_docs.s(
                            export.pk,
                            corpus_pk,
                            analysis_pks,
                            annotation_filter_mode,
                        ),
                    ),
                    on_demand_post_processors.si(export.pk, corpus_pk),
                ),
            ).apply_async()
        elif export.format == ExportType.OPEN_CONTRACTS_V2.value:
            package_corpus_export_v2.delay(
                export_id=export.pk,
                corpus_pk=int(corpus_pk),
                include_conversations=include_conversations,
                include_action_trail=include_action_trail,
                analysis_pk_list=analysis_pks,
                annotation_filter_mode=annotation_filter_mode,
            )
        elif export.format == ExportType.FUNSD.value:
            chain(
                chord(
                    group(
                        convert_doc_to_funsd.s(
                            export.creator_id,
                            doc_id,
                            corpus_pk,
                            analysis_pks,
                            annotation_filter_mode,
                            export_id=export.pk,
                        )
                        for doc_id in doc_ids
                    ),
                    package_funsd_exports.s(export.pk, corpus_pk, analysis_pks),
                ),
                on_demand_post_processors.si(export.pk, corpus_pk),
            ).apply_async()
        else:
            return False
        return True

    @staticmethod
    def get_for_processing(export_id: int) -> UserExport:
        """Load the stored requester afresh; rejection never becomes anonymous."""
        export = UserExport.objects.select_related("creator").get(pk=export_id)
        if export.creator is None or not export.creator.is_active:
            raise PermissionError("Export requester is inactive or missing")
        return export

    @staticmethod
    def record_failure(export_id: int, error: Exception) -> None:
        """Mark the export as failed and withdraw any file it already has.

        The file is the input of the stage that failed, for example the PDFs
        that were still to be redacted. Never raises: the caller is about to
        re-raise ``error``. Loads the row directly, because an export whose
        requester was disabled has failed too.
        """
        try:
            export = UserExport.objects.get(pk=export_id)
            file_name, storage = export.file.name, export.file.storage
            export.file = ""
            export.errors = str(error) or type(error).__name__
            export.finished = None
            export.backend_lock = False
            export.save()
            if file_name:
                storage.delete(file_name)
        except Exception:
            logger.exception("Could not record the failure of export %s", export_id)

    @classmethod
    def get_corpus_context(
        cls, export_id: int, corpus_id: int
    ) -> tuple[UserExport, Corpus]:
        """Recheck StartCorpusExport's corpus READ gate at stage execution.

        This authorizes the corpus. Producers also check active membership
        and apply source visibility when selecting annotations and labels.
        """
        export = cls.get_for_processing(export_id)
        corpus = cls.get_or_none(Corpus, corpus_id, export.creator)
        if corpus is None:
            raise Corpus.DoesNotExist("Corpus matching query does not exist.")
        return export, corpus

    @classmethod
    def get_document_context(
        cls, export_id: int, corpus_id: int, document_id: int
    ) -> tuple[UserExport, Corpus, Document]:
        """Recheck the active path selected at enqueue, including CAML sources."""
        export, corpus = cls.get_corpus_context(export_id, corpus_id)
        document = CorpusDocumentService.get_corpus_documents(
            export.creator, corpus, include_caml=True
        ).get(pk=document_id)
        return export, corpus, document

"""Extract result queries requiring source, parent and document access."""

from collections.abc import Iterable
from typing import Any, Optional
from uuid import uuid4

from django.contrib.auth.models import AnonymousUser
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q, QuerySet
from django.utils import timezone

from opencontractserver.corpuses.models import Corpus, CorpusAction
from opencontractserver.extracts.models import Column, Datacell, Extract, Fieldset
from opencontractserver.shared.db_utils import hold_row, lock_current
from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization.corpuses import (
    covered_documents,
)
from opencontractserver.shared.services.authorization.deletion import (
    column_reaches_beyond,
)
from opencontractserver.shared.services.authorization.ethical_walls import fence
from opencontractserver.shared.services.authorization.other_rules import also_decides
from opencontractserver.shared.services.conventions import ServiceResult
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.celery_tasks import get_extract_task_by_name
from opencontractserver.utils.extract import create_and_setup_extract
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user


class ExtractService(BaseService):
    """
    Optimized queries for Extract model with hybrid permission model.

    Permission model:
    - Extract has its own permissions (can be shared independently)
    - BUT visibility requires corpus permissions too
    - Datacells within are filtered by document permissions
    """

    # The same whether there is none or ``user`` may not change it.
    FIELDSET_NOT_FOUND = (
        "Fieldset not found or you do not have permission to update it."
    )

    @classmethod
    def editable_fieldsets(cls, user):
        """Extraction schemas that ``user`` may change. A corpus manages its metadata schema."""
        return Fieldset.objects.filter(
            cls.by_own_rights(Fieldset, user, PermissionTypes.UPDATE),
            corpus__isnull=True,
        )

    @classmethod
    def editable_columns(cls, user):
        """The columns of those schemas."""
        return Column.objects.filter(
            fence(Column, user, PermissionTypes.UPDATE),
            fieldset__in=cls.editable_fieldsets(user),
        )

    @classmethod
    def previewed_extracts(cls):
        """Public extracts of public corpuses. A link preview names them.

        That is all of an extract that somebody sees without signing in.
        """
        visitor = AnonymousUser()
        return Extract.objects.filter(
            cls.by_own_rights(Extract, visitor),
            corpus__in=cls.filter_visible(Corpus, visitor),
        )

    @classmethod
    def extract_annotation_ids(cls, user, extract_id, document_id):
        """What the cells of an extract quote from a document, for whoever sees the cells."""
        cells = Datacell.objects.filter(extract_id=extract_id, document_id=document_id)
        shown = cls.allowed(cells, user, PermissionTypes.READ)
        return shown.values_list("sources__id", flat=True)

    @staticmethod
    def editable_fieldset(user, fieldset_id) -> "Fieldset | None":
        """An extraction schema that the user may change."""
        return BaseService.one_of(
            ExtractService.editable_fieldsets(user),
            fieldset_id,
            user,
            PermissionTypes.UPDATE,
            among=Fieldset.objects.filter(corpus__isnull=True),
        )

    @staticmethod
    def editable_column(user, column_id) -> "Column":
        """A column of such a schema. Raises ``Column.DoesNotExist``."""
        return BaseService.one_of(
            ExtractService.editable_columns(user),
            column_id,
            user,
            PermissionTypes.UPDATE,
            among=ExtractService._schema_columns(),
            required=True,
        )

    @staticmethod
    def create_fieldset(user, *, name: str, description: str) -> "Fieldset":
        """An extraction schema of ``user``, without a column so far."""
        fieldset = Fieldset.objects.create(
            name=name, description=description, creator=user
        )
        set_permissions_for_obj_to_user(
            user, fieldset, [PermissionTypes.CRUD], is_new=True
        )
        return fieldset

    @classmethod
    def update_fieldset(
        cls,
        user,
        fieldset_id,
        *,
        name: str | None = None,
        description: str | None = None,
    ) -> ServiceResult["Fieldset"]:
        """Rename or describe an extraction schema. ``None`` leaves a text as it is."""
        fieldset = cls.editable_fieldset(user, fieldset_id)
        if fieldset is None:
            return ServiceResult.failure(cls.FIELDSET_NOT_FOUND)
        if name is not None:
            fieldset.name = name
        if description is not None:
            fieldset.description = description
        fieldset.save()
        return ServiceResult.success(fieldset)

    @staticmethod
    def _add_column(user, fieldset: "Fieldset", **fields: Any) -> "Column":
        column = Column.objects.create(fieldset=fieldset, creator=user, **fields)
        set_permissions_for_obj_to_user(
            user, column, [PermissionTypes.CRUD], is_new=True
        )
        return column

    @classmethod
    def create_column(
        cls, user, fieldset_pk, *, task_name: str | None = None, **fields: Any
    ) -> ServiceResult["Column"]:
        """A new column of a schema that ``user`` may change.

        Raises ``ValueError`` for a ``task_name`` that ``_extract_task`` does not take.
        """
        fieldset = cls.editable_fieldset(user, fieldset_pk)
        if fieldset is None:
            return ServiceResult.failure(cls.SCHEMA_REFUSED)
        if task_name is not None:
            fields["task_name"] = cls._extract_task(user, task_name)
        return ServiceResult.success(cls._add_column(user, fieldset, **fields))

    @classmethod
    def update_column(
        cls, user, column_id, *, task_name: str | None = None, **changes: Any
    ) -> "Column":
        """Change these fields of an ``editable_column``. One that is ``None`` stays as it
        is. Raises like that and like ``create_column``."""
        column = cls.editable_column(user, column_id)
        if task_name is not None:
            column.task_name = cls._extract_task(user, task_name)
        for field, value in changes.items():
            if value is not None:
                setattr(column, field, value)
        column.save()
        return column

    @classmethod
    def _extract_task(cls, user, task_name: str) -> str:
        """A registered extract task, or the name a column the user can read has.

        Clients send a column's own name back when they edit or copy it. A name
        whose task is gone is safe to keep: only registered tasks are ever run.
        """
        if (
            get_extract_task_by_name(task_name) is None
            and not Column.objects.filter(
                fieldset__in=cls.filter_visible(Fieldset, user), task_name=task_name
            ).exists()
        ):
            raise ValueError(f"{task_name} is not one of the registered extract tasks.")
        return task_name

    @staticmethod
    def _schema_columns() -> QuerySet:
        """The others belong to a metadata schema, which is changed in its corpus."""
        return Column.objects.filter(fieldset__corpus__isnull=True)

    @staticmethod
    def _editable(user) -> QuerySet:
        """Extracts the user can read and UPDATE."""
        return BaseService.allowed(Extract.objects.all(), user, PermissionTypes.UPDATE)

    @classmethod
    def editable_datacell(cls, user, datacell_id) -> "Datacell":
        """A cell the user may approve, reject or correct.

        That takes UPDATE on the extract, as its creator or through a grant, and
        READ on the document. Raises ``Datacell.DoesNotExist``.
        """
        # Metadata values belong to no extract. They are set through their corpus.
        cells = Datacell.objects.filter(extract__isnull=False)
        update = PermissionTypes.UPDATE
        return cls.one_of(
            cls.allowed(cells, user, update),
            datacell_id,
            user,
            update,
            among=cells,
            required=True,
        )

    @classmethod
    def approve_datacell(cls, user, datacell_id) -> "Datacell":
        """Mark a cell as right. Raises like ``editable_datacell``, and so do the next two."""
        return cls._review(user, datacell_id, approved_by=user, rejected_by=None)

    @classmethod
    def reject_datacell(cls, user, datacell_id) -> "Datacell":
        return cls._review(user, datacell_id, approved_by=None, rejected_by=user)

    @classmethod
    def correct_datacell(cls, user, datacell_id, data: Any) -> "Datacell":
        return cls._review(user, datacell_id, corrected_data=data)

    @classmethod
    def _review(cls, user, datacell_id, **changes: Any) -> "Datacell":
        cell = cls.editable_datacell(user, datacell_id)
        for field, value in changes.items():
            setattr(cell, field, value)
        cell.save(update_fields=[*changes, "modified"])
        return cell

    @classmethod
    def lock_editable(cls, user, extract_id, *, among=None) -> "Extract | None":
        """An extract that ``user`` may change, locked until the transaction ends.

        Its corpus and its documents go together, and its corpus decides which fieldsets
        go with it. All of them stay the same until then. ``among`` is for ``refused``.
        """
        update = PermissionTypes.UPDATE
        found = cls.one_of(cls._editable(user), extract_id, user, update, among=among)
        if found is None:
            return None
        try:
            extract = cls._lock_with_corpus(found)
        except Extract.DoesNotExist:
            return None
        # It may have moved to another corpus before it was locked.
        return None if cls.require_permission(extract, user, update) else extract

    @staticmethod
    def _lock_with_corpus(extract: Extract) -> Extract:
        """``extract`` as it is now. It leaves its corpus only once that is unlocked.

        The corpus comes first: whoever publishes or deletes one locks it, and then its
        documents and its extracts.
        """
        while True:
            with transaction.atomic():
                hold_row(Corpus.objects.filter(pk=extract.corpus_id))
                current = lock_current(extract)
                if current.corpus_id == extract.corpus_id:
                    return current
                # Let go of both. Whoever holds the corpus that it is in now can be
                # waiting for one of them.
                transaction.set_rollback(True)
            extract = current

    @classmethod
    def editable_for_documents(cls, user, extract_id) -> "Extract":
        """Changing membership requires a readable, open extract and UPDATE.

        The extract stays in its corpus until the transaction ends.
        """
        extract = cls.lock_editable(
            user, extract_id, among=Extract.objects.filter(finished__isnull=True)
        )
        if extract is None:
            raise PermissionError("Extract not found or access denied.")
        if extract.finished is not None:
            raise ValueError("A finished extract cannot be edited.")
        return extract

    @classmethod
    def add_documents(cls, user, extract_pk, document_pks: Iterable[Any]) -> list[Any]:
        """Add those that a run accepts (``filter_documents_in_scope``), and return them.

        Raises like ``editable_for_documents``.
        """
        from opencontractserver.documents.models import Document

        document_pks = list(document_pks)
        named = Document.objects.filter(pk__in=document_pks)
        with transaction.atomic():
            extract = cls.editable_for_documents(user, extract_pk)
            documents = list(cls.filter_documents_in_scope(user, extract.corpus, named))
            extract.documents.add(*documents)
        left_out = {int(pk) for pk in document_pks} - {doc.pk for doc in documents}
        cls._note_left_out(user, extract, left_out, PermissionTypes.CREATE)
        return documents

    @classmethod
    def remove_documents(
        cls, user, extract_pk, document_pks: Iterable[int]
    ) -> list[Any]:
        """The same for taking documents out again."""
        document_pks = set(document_pks)
        with transaction.atomic():
            extract = cls.editable_for_documents(user, extract_pk)
            named = extract.documents.filter(pk__in=document_pks)
            documents = list(cls.filter_documents_in_scope(user, extract.corpus, named))
            extract.documents.remove(*documents)
        left_out = document_pks - {doc.pk for doc in documents}
        cls._note_left_out(user, extract, left_out, PermissionTypes.UPDATE)
        return documents

    @staticmethod
    def _note_left_out(user, extract: "Extract", document_pks, action) -> None:
        """An extract takes READ on the document itself, also from readers of its corpus."""
        from opencontractserver.documents.models import Document

        BaseService.went_without(user, Document, document_pks)
        corpus = () if extract.corpus_id is None else (extract.corpus_id,)
        covered = covered_documents(user, *corpus)
        if action == PermissionTypes.UPDATE:  # What is not in it cannot be taken out.
            covered = covered.filter(pk__in=extract.documents.values("pk"))
        BaseService.went_without(user, Document, document_pks, action, among=covered)

    @classmethod
    def add_upload(cls, user, extract_pk, document) -> None:
        """Add a document that ``user`` has just uploaded, or raise."""
        from opencontractserver.documents.models import Document

        with transaction.atomic():
            extract = cls.editable_for_documents(user, extract_pk)
            uploaded = Document.objects.filter(pk=document.pk)
            if not cls.filter_documents_in_scope(
                user, extract.corpus, uploaded
            ).exists():
                raise ValueError("The document is not in the extract's corpus")
            extract.documents.add(document)

    @classmethod
    def update(
        cls,
        user,
        extract_pk,
        *,
        name: str | None = None,
        error: str | None = None,
        corpus_pk: Any = None,
        fieldset_pk: Any = None,
    ) -> ServiceResult["Extract"]:
        """Change these fields of an extract. One that is ``None`` stays as it is.

        It can move to a corpus that has all of its documents. Its schema has to go with
        the corpus that it is in afterwards.
        """
        with transaction.atomic():
            # The corpus and the fieldset have to go together when they are saved.
            extract = cls.lock_editable(user, extract_pk)
            if extract is None:
                return ServiceResult.failure(
                    "Extract not found or you don't have permission to update it."
                )
            if name is not None:
                extract.name = name
            if error is not None:
                extract.error = error
            if corpus_pk is not None:
                corpus = cls.get_or_none(Corpus, corpus_pk, user)
                if corpus is None:
                    return ServiceResult.failure(
                        "Corpus not found or you don't have permission to use it."
                    )
                documents = extract.documents.all()
                there = cls.filter_documents_in_scope(user, corpus, documents)
                if there.count() != documents.count():
                    return ServiceResult.failure(
                        "Some of this extract's documents are not in that corpus."
                    )
                extract.corpus = corpus
            if fieldset_pk is not None or corpus_pk is not None:
                fieldset = cls.schema_for(
                    user,
                    extract.fieldset_id if fieldset_pk is None else fieldset_pk,
                    extract.corpus,
                )
                if fieldset is None:
                    return ServiceResult.failure(
                        "Fieldset not found or you don't have permission to use it."
                    )
                extract.fieldset = fieldset
            extract.save()
            extract.refresh_from_db()
        return ServiceResult.success(extract)

    CORPUS_REFUSED = "Corpus not found, or you may not start an extract in it."
    SCHEMA_REFUSED = "Fieldset not found or access denied."
    DOCUMENT_REFUSED = "Document not found or access denied."

    @classmethod
    def for_action(
        cls, action, corpus, fieldset, creator_id: int
    ) -> tuple["Extract", bool]:
        """The extract that collects the cells of ``action`` in ``corpus``, and whether
        it is new. It stays in the corpus until the transaction ends.

        Its name and its creator can change, so they are not what it is found by.
        """
        # As in ``_lock_with_corpus``. None of its extracts can leave it from here on.
        hold_row(Corpus.objects.filter(pk=corpus.pk))
        return Extract.objects.get_or_create(
            corpus=corpus,
            fieldset=fieldset,
            corpus_action=action,
            defaults={
                "name": f"Action {action.name} for {corpus.title}",
                "creator_id": creator_id,
            },
        )

    @classmethod
    def startable(cls, user, extract_id) -> "Extract | None":
        """The extract, if ``user`` may run it: with UPDATE on it and on its corpus, as for
        a new one (``corpus_to_run_in``), and READ on its schema.

        ``run_extract`` asks again.
        """
        corpuses = cls.allowed(Corpus.objects.all(), user, PermissionTypes.UPDATE)
        return cls.one_of(
            cls._editable(user).filter(
                Q(corpus__isnull=True) | Q(corpus__in=corpuses),
                fieldset__in=cls.filter_visible(Fieldset, user),
            ),
            extract_id,
            user,
            PermissionTypes.UPDATE,
        )

    @classmethod
    def corpus_to_run_in(cls, user, corpus_id) -> "Corpus | None":
        """The corpus, if ``user`` may start an extract in it. That takes UPDATE, however
        it is started, as running an analyzer there does."""
        return cls.get_or_none(Corpus, corpus_id, user, PermissionTypes.UPDATE)

    @classmethod
    def schema_for(
        cls, user, fieldset_id, corpus: "Corpus | None"
    ) -> "Fieldset | None":
        """A schema that ``user`` can read and that goes with ``corpus``: the metadata
        schema of another corpus does not."""
        fieldset = cls.get_or_none(Fieldset, fieldset_id, user)
        if fieldset is None:
            return None
        if fieldset.corpus_id and fieldset.corpus_id != (corpus and corpus.pk):
            cls.went_without(user, Fieldset, [fieldset_id])
            return None
        return fieldset

    @classmethod
    def set_up(
        cls,
        user,
        *,
        name: str,
        corpus_id: Any = None,
        fieldset_id: Any = None,
        fieldset_name: str | None = None,
        fieldset_description: str | None = None,
    ) -> "ServiceResult[Extract]":
        """A new extract of ``user`` that does not run yet, in a corpus or on its own, with
        a schema that is there or an empty one of its own."""
        corpus = None
        if corpus_id is not None:
            corpus = cls.corpus_to_run_in(user, corpus_id)
            if corpus is None:
                return ServiceResult.failure(
                    "You don't have permission to create an extract for this corpus."
                )
        if fieldset_id is not None:
            fieldset = cls.schema_for(user, fieldset_id, corpus)
            if fieldset is None:
                return ServiceResult.failure(cls.SCHEMA_REFUSED)
        else:
            if fieldset_name is None:
                fieldset_name = f"{name} Fieldset"
            if fieldset_description is None:
                fieldset_description = f"Autogenerated {fieldset_name}"
            fieldset = cls.create_fieldset(
                user, name=fieldset_name, description=fieldset_description
            )
        return ServiceResult.success(
            cls.create(user, name=name, corpus=corpus, fieldset=fieldset)
        )

    @classmethod
    def create(
        cls,
        user,
        *,
        name: str,
        fieldset: "Fieldset",
        corpus: "Corpus | None" = None,
        document_ids: Iterable[Any] | None = None,
        corpus_action: "CorpusAction | None" = None,
        start: bool = False,
        **fields: Any,
    ) -> "Extract":
        """A new extract of ``user``, which runs at once with ``start``.

        ``corpus_to_run_in`` and ``schema_for`` have found the corpus and the schema. Of
        ``document_ids``, or of all documents in the corpus, it gets those that a run
        accepts (``filter_documents_in_scope``).
        """
        from opencontractserver.corpuses.services import CorpusDocumentService
        from opencontractserver.documents.models import Document

        documents = Document.objects.none()
        if document_ids is not None:
            documents = cls.filter_documents_in_scope(
                user, corpus, Document.objects.filter(pk__in=list(document_ids))
            )
        elif corpus is not None:
            documents = CorpusDocumentService.get_corpus_documents_visible_to_user(
                user, corpus
            )
        with transaction.atomic():
            extract = create_and_setup_extract(
                user.pk,
                corpus=corpus,
                fieldset=fieldset,
                name=name,
                document_ids=list(documents.values_list("pk", flat=True)),
                corpus_action=corpus_action,
                **fields,
            )
            if start:
                cls.run(user, extract)
        return extract

    # In what an iteration differs from the extract that it starts from.
    ITERATION_AXES = ("MODEL", "DOCUMENT_VERSIONS", "FIELDSET")

    @classmethod
    def iterate(
        cls,
        user,
        source_pk,
        axis: str,
        *,
        name: str | None = None,
        model_config: dict[str, Any] | None = None,
        column_overrides: dict[int, dict[str, Any] | None] | None = None,
        start: bool = False,
    ) -> ServiceResult["Extract"]:
        """A new extract after the model of an earlier one, which becomes its parent.

        It takes READ on the earlier one and on its schema, and the right to start an
        extract in its corpus. ``column_overrides`` has the fields to change in the copy of
        the schema, by the ID of the original column.
        """
        if axis not in cls.ITERATION_AXES:
            return ServiceResult.failure(
                f"axis must be one of {', '.join(cls.ITERATION_AXES)}"
            )
        sources = cls.filter_visible(Extract, user).select_related("fieldset", "corpus")
        source = cls.find(sources, source_pk, user)
        if source and not cls.is_readable(Fieldset, source.fieldset_id, user):
            source = None
        if source and source.corpus_id:
            if cls.corpus_to_run_in(user, source.corpus_id) is None:
                source = None
        if source is None:
            cls.went_without(user, Extract, [source_pk])
            return ServiceResult.failure(
                "Source extract not found or you don't have permission to read it."
            )

        # Shared fieldsets are the right call for MODEL/DOC drift testing
        # because we want the column definitions to stay byte-identical.
        fieldset = source.fieldset
        if axis == "FIELDSET":
            fieldset = cls._copy_schema(user, fieldset, column_overrides or {})

        # N counts existing siblings + the source itself, so users can't easily
        # collide names by repeated forking.
        if not name:
            iterations = cls.filter_visible(Extract, user).filter(parent_extract=source)
            name = f"{source.name} (iteration {iterations.count() + 1})"

        extract = cls.create(
            user,
            name=name,
            corpus=source.corpus,
            fieldset=fieldset,
            document_ids=[doc.pk for doc in cls._iteration_documents(source, axis)],
            start=start,
            parent_extract=source,
            # A copy, so that later changes of the parent don't leak in.
            model_config=dict(
                (source.model_config or {}) if model_config is None else model_config
            ),
        )
        return ServiceResult.success(extract)

    @classmethod
    @transaction.atomic
    def _copy_schema(
        cls, user, source: "Fieldset", overrides: dict[int, dict[str, Any] | None]
    ) -> "Fieldset":
        """The copy is the user's own, so it leaves out what a wall keeps them from
        reading."""
        copy = cls.create_fieldset(
            user, name=f"{source.name} (iteration)", description=source.description
        )
        given = {pk: changes for pk, changes in overrides.items() if changes}
        shown = cls.filter_visible(Column, user)
        for column in shown.filter(fieldset=source).order_by("pk"):
            own = given.get(column.pk, {})
            task_name = column.task_name
            if "task_name" in own:
                task_name = cls._extract_task(user, own["task_name"])
            cls._add_column(
                user,
                copy,
                name=own.get("name", column.name),
                query=own.get("query", column.query),
                match_text=own.get("match_text", column.match_text),
                must_contain_text=own.get(
                    "must_contain_text", column.must_contain_text
                ),
                output_type=own.get("output_type", column.output_type),
                limit_to_label=own.get("limit_to_label", column.limit_to_label),
                instructions=own.get("instructions", column.instructions),
                extract_is_list=own.get("extract_is_list", column.extract_is_list),
                task_name=task_name,
                data_type=column.data_type,
                validation_config=column.validation_config,
                is_manual_entry=column.is_manual_entry,
                default_value=column.default_value,
                help_text=column.help_text,
                display_order=column.display_order,
            )
        return copy

    @staticmethod
    def _iteration_documents(source: "Extract", axis: str) -> list[Any]:
        """Pick the document set for a new iteration.

        - DOCUMENT_VERSIONS: re-resolve every doc in the parent to the *current*
          Document in its ``version_tree_id`` so the iteration runs against the
          latest content.
        - All other axes: keep the parent's exact pinned Document PKs so the
          diff is apples-to-apples.
        """
        from opencontractserver.documents.models import Document

        parent_docs = list(source.documents.all())
        if axis != "DOCUMENT_VERSIONS":
            return parent_docs

        tree_ids = [d.version_tree_id for d in parent_docs if d.version_tree_id]
        if not tree_ids:
            return parent_docs
        current_by_tree = {
            d.version_tree_id: d
            for d in Document.objects.filter(
                version_tree_id__in=tree_ids, is_current=True
            )
        }
        # Fall back to the original Document if no current row exists for a tree
        # (e.g. soft-deleted) so the iteration set always matches the parent shape.
        return [current_by_tree.get(d.version_tree_id, d) for d in parent_docs]

    @classmethod
    def start_for_document(
        cls, user, document_id, fieldset_id, corpus_id=None
    ) -> ServiceResult["Extract"]:
        """Run a schema on one document, in a corpus or by itself."""
        from opencontractserver.documents.models import Document

        document = cls.get_or_none(
            Document, document_id, user, wanted_for=PermissionTypes.CREATE
        )
        corpus = None
        if corpus_id:
            corpus = cls.corpus_to_run_in(user, corpus_id)
            if corpus is None:
                return ServiceResult.failure(cls.CORPUS_REFUSED)
        fieldset = cls.schema_for(user, fieldset_id, corpus)
        if fieldset is None:
            return ServiceResult.failure(cls.SCHEMA_REFUSED)
        if (
            document is None
            or not cls.filter_documents_in_scope(
                user, corpus, Document.objects.filter(pk=document.pk)
            ).exists()
        ):
            return ServiceResult.failure(cls.DOCUMENT_REFUSED)
        extract = cls.create(
            user,
            name=f"Extract {uuid4()} for {document.title}",
            corpus=corpus,
            fieldset=fieldset,
            document_ids=[document.pk],
            start=True,
        )
        return ServiceResult.success(extract)

    @classmethod
    def start(cls, user, extract_id) -> "Extract | None":
        """Run an extract that is there already (``startable``)."""
        extract = cls.startable(user, extract_id)
        if extract is not None:
            cls.run(user, extract)
        return extract

    @staticmethod
    def run(user, extract: "Extract") -> None:
        """Queue a run of ``extract``, which ``user`` may start."""
        from opencontractserver.tasks.extract_orchestrator_tasks import run_extract

        extract.started = timezone.now()
        extract.error = None
        extract.save(update_fields=["started", "error", "modified"])
        transaction.on_commit(
            lambda: run_extract.s(str(extract.pk), user.pk).apply_async()
        )

    NOT_RUN = "The run did not begin: whoever started it may not run it any more."

    @classmethod
    def call_off(cls, extract: "Extract") -> None:
        """For a queued run that its person may no longer start. It counts as failed, and
        somebody else can start it again. If a run ended after the last start, this is an
        old start, and the results stay as they are."""
        running = Q(finished__isnull=True) | Q(finished__lt=F("started"))
        Extract.objects.filter(running, pk=extract.pk).update(
            error=cls.NOT_RUN, modified=timezone.now()
        )

    @classmethod
    def delete_column(cls, user, column_pk) -> ServiceResult[None]:
        """Delete a column of an extraction schema. For its author only.

        Its values go with it, in every extract that uses the schema. So nobody may
        delete a column with values that they could not delete otherwise.
        """
        delete = PermissionTypes.DELETE
        with transaction.atomic():
            # The lock keeps an extract from adding a value after the check.
            columns = Column.objects.select_for_update(of=("self",))
            columns = columns.filter(
                fieldset__in=ExtractService.editable_fieldsets(user)
            )
            column = cls.own_row(
                columns, column_pk, user, delete, among=cls._schema_columns()
            )
            if column is None:
                return ServiceResult.failure("Column not found or access denied.")
            if column_reaches_beyond(user, column):
                cls.refused(user, column, delete)
                return ServiceResult.failure(
                    "This column has values in an extract that you cannot delete."
                )
            if kept := cls.require_deletable(column, user):
                return ServiceResult.failure(kept)
            cls.log_action("Deleted", column, user)
            column.delete()
        return ServiceResult.success(None)

    @classmethod
    def check_extract_permission(
        cls, user, extract_id: int
    ) -> tuple[bool, Optional["Extract"]]:
        """
        Check if user can access an extract.
        Returns (has_permission, extract_object)

        Args:
            user: The requesting user
            extract_id: The extract ID to check
        """
        row = cls.get_or_none(Extract, extract_id, user)
        return row is not None, row

    @classmethod
    def get_visible_extracts(
        cls,
        user,
        corpus_id: Optional[int] = None,
    ) -> QuerySet:
        """
        Get extracts visible to user based on:
        1. User has permission on extract object
        2. User has READ permission on corpus

        Args:
            user: The requesting user
            corpus_id: Optional corpus ID to scope the query
        """
        qs = cls.filter_visible(Extract, user)
        if corpus_id is not None:
            qs = qs.filter(corpus_id=corpus_id)
        qs = (
            qs.annotate(
                _fieldset_visible=Exists(
                    cls.filter_visible(Fieldset, user).filter(
                        pk=OuterRef("fieldset_id")
                    )
                )
            )
            .select_related("fieldset", "corpus", "creator", "corpus_action")
            .prefetch_related("fieldset__columns")
        )

        return qs

    @classmethod
    def get_extract_datacells(
        cls, extract: "Extract", user, document_id: Optional[int] = None
    ) -> QuerySet:
        """
        Get datacells from an extract, filtered by document permissions.
        """
        qs = cls.filter_visible(Datacell, user).filter(extract=extract)
        if document_id is not None:
            qs = qs.filter(document_id=document_id)
        else:
            qs = qs.filter(document__in=extract.documents.values("pk"))

        return (
            qs.annotate(
                _column_visible=Exists(
                    cls.filter_visible(Column, user).filter(pk=OuterRef("column_id"))
                )
            )
            .select_related(
                "extract",
                "column",
                "column__fieldset",
                "document",
                "approved_by",
                "rejected_by",
            )
            .order_by("pk")
        )

    @classmethod
    def get_visible_documents(cls, extract: "Extract", user) -> QuerySet:
        """Return the extract's documents the ``user`` can READ.

        Effective permission is ``MIN(document, corpus)`` per CLAUDE.md, so a
        single bulk ``visible_to_user`` filter replaces a per-document
        permission loop (no N+1). Mirrors the document-filtering used by
        :meth:`get_extract_datacells`.

        scoped admin access (2026-05): superusers are computed like a normal
        user — ``visible_to_user`` carries no all-documents bypass.
        """
        from opencontractserver.documents.models import Document

        return (
            cls.filter_visible(Document, user)
            .filter(id__in=extract.documents.values("id"))
            .order_by("pk")
        )

    @classmethod
    def filter_documents_in_scope(cls, user, corpus, documents: QuerySet) -> QuerySet:
        """Narrow ``documents`` to those a cell run over ``corpus`` accepts.

        Use it wherever documents are added to an extract, so no row is stored
        that ``cell_document.authorized_corpus`` will refuse at run time. Bulk
        adds of a whole corpus may call
        ``CorpusDocumentService.get_corpus_documents_visible_to_user`` directly:
        it is the same rule. Extraction returns and persists document text, so
        a corpus extract uses the ``MIN(document, corpus)`` semantic
        (:meth:`CorpusDocumentService.get_corpus_documents_visible_to_user`),
        like authority enrichment. That service requires a *live* path, a
        subset of the surviving paths the worker accepts, so every row admitted
        here passes the worker unless access or membership changes later. A
        corpus-less extract runs any document the user can read.
        """
        from opencontractserver.corpuses.services import CorpusDocumentService
        from opencontractserver.documents.models import Document

        if corpus is None:
            allowed = cls.filter_visible(Document, user)
        else:
            allowed = CorpusDocumentService.get_corpus_documents_visible_to_user(
                user, corpus, include_caml=True
            )
        return documents.filter(pk__in=allowed.values("pk"))


also_decides(
    "corpuses.Corpus",
    "start an extract in it",
    "extracts/services/extract_service.py::corpus_to_run_in",
    lambda user, corpus: ExtractService.corpus_to_run_in(user, corpus.pk),
)
also_decides(
    "extracts.Extract",
    "run it",
    "extracts/services/extract_service.py::startable",
    lambda user, extract: ExtractService.startable(user, extract.pk),
)


def _deletes_column(user, column) -> bool:
    return (
        ExtractService.owns(user, column, PermissionTypes.DELETE, attempt=False)
        and ExtractService.editable_fieldsets(user)
        .filter(pk=column.fieldset_id)
        .exists()
        and not column_reaches_beyond(user, column)
        and not ExtractService.require_deletable(column, user)
    )


also_decides(
    "extracts.Column",
    "delete it from an extraction schema, with its values",
    "extracts/services/extract_service.py::delete_column",
    _deletes_column,
)

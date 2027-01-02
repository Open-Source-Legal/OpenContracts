"""The labels of a corpus: those that people pick, and those that imports, worker uploads
and agents put on what they create."""

from collections.abc import Iterable, Mapping
from typing import Any, NamedTuple

from django.db import transaction

from opencontractserver.annotations.models import AnnotationLabel, LabelSet
from opencontractserver.annotations.services.label_service import LabelService
from opencontractserver.constants.annotations import BUILT_IN_LABELS
from opencontractserver.corpuses.models import Corpus
from opencontractserver.shared.services.base import BaseService
from opencontractserver.shared.services.conventions import ServiceResult
from opencontractserver.types.enums import LabelType, PermissionTypes

KindAndText = tuple[str, str]


class OfferedLabels(NamedTuple):
    """What somebody may pick from in a corpus. ``labels`` is ``None`` without a set."""

    labels: list[AnnotationLabel] | None
    can_add: bool


class FoundLabels(NamedTuple):
    """What a search in a corpus found or added, and the label set of the corpus now."""

    labels: list[AnnotationLabel]
    label_set: LabelSet | None
    can_read_set: bool
    label_is_new: bool = False
    set_is_new: bool = False


class CorpusLabelService(BaseService):
    CORPUS_NOT_FOUND = "Corpus not found"

    @classmethod
    def list_offered(
        cls, user: Any, corpus_pk: Any, *, label_type: str | None = None
    ) -> ServiceResult[OfferedLabels]:
        """The labels that ``user`` may put on something in a corpus (``offered_labels``),
        and whether they may add more."""
        corpus = cls.get_or_none(Corpus, corpus_pk, user)
        if corpus is None:
            return ServiceResult.failure(cls.CORPUS_NOT_FOUND)
        can_add = cls.user_has(
            corpus, user, PermissionTypes.UPDATE
        ) and LabelService.can_extend_labels(user, corpus, attempt=False)
        if corpus.label_set is None:
            return ServiceResult.success(OfferedLabels(None, can_add))
        labels = LabelService.offered_labels(user, corpus)
        if label_type:
            labels = labels.filter(label_type=label_type)
        return ServiceResult.success(OfferedLabels(list(labels), can_add))

    @classmethod
    @transaction.atomic
    def find_or_add(
        cls,
        user: Any,
        corpus_pk: Any,
        *,
        text: str,
        label_type: str,
        new_label: Any = None,
        set_title: str | None = None,
        set_description: str | None = None,
    ) -> ServiceResult[FoundLabels]:
        """The offered labels with ``text`` in them, or ``new_label`` if there are none.

        It is for whoever may edit the corpus. ``new_label`` is a serializer with the label
        to add, and raises if there can be no label like that. The title and the
        description are for the label set that the corpus gets for it, if it has none or
        only the default.
        """
        corpus = cls.get_or_none(Corpus, corpus_pk, user)
        if corpus is None:
            return ServiceResult.failure(cls.CORPUS_NOT_FOUND)
        refusal = cls.require_permission(
            corpus,
            user,
            PermissionTypes.UPDATE,
            error_message="You don't have permission to update this corpus",
        )
        if refusal:
            return ServiceResult.failure(refusal)
        if new_label is not None:
            new_label.is_valid(raise_exception=True)
            # Without the spaces around it, as it is saved.
            text = new_label.validated_data["text"]

        before = corpus.label_set
        labels: list[AnnotationLabel] = []
        if before is not None:
            offered = LabelService.offered_labels(user, corpus)
            labels = list(offered.filter(text__icontains=text, label_type=label_type))
        adding = new_label is not None and not labels
        if adding:
            # The set can have this label already, but not for this user.
            taken = (
                before is not None
                and before.annotation_labels.filter(
                    text=text, label_type=label_type
                ).exists()
            )
            # Asked first, because it leaves the record of a refusal.
            if not LabelService.can_extend_labels(user, corpus) or taken:
                return ServiceResult.failure(
                    "Label set not found or permission denied."
                )
            added = corpus.ensure_labels_and_labelset(
                label_data={text: new_label.validated_data},
                creator_id=user.pk,
                set_title=set_title or f"{corpus.title} Labels",
                set_description=set_description or f"Labels for {corpus.title}",
            )
            labels = list(added.values())
        label_set = corpus.label_set
        return ServiceResult.success(
            FoundLabels(
                labels=labels,
                label_set=label_set,
                can_read_set=label_set is not None
                and cls.user_has(label_set, user, PermissionTypes.READ),
                label_is_new=adding,
                set_is_new=label_set != before,
            )
        )

    @classmethod
    def default_set(cls, user) -> LabelSet | None:
        """What a new corpus starts with if ``user`` chose no label set: the default one of
        this installation, if they can read it."""
        return cls.filter_visible(LabelSet, user).filter(is_default=True).first()

    @classmethod
    def can_use(cls, user, corpus: Corpus | None, label_pk: Any) -> bool:
        """Whether ``user`` may put this label on something in ``corpus``: one that they can
        read, or one of its label set."""
        return LabelService.can_use_label(user, corpus, label_pk)

    @classmethod
    def ensure(
        cls, user, corpus: Corpus, *groups: Mapping[str, Mapping[str, Any]]
    ) -> list[dict[str, AnnotationLabel]]:
        """The label for every definition, keyed as in each group.

        Labels the set of the corpus already has are reused, and
        ``require_right_to_add`` decides about the others. Every definition names
        its ``label_type``. ``text`` defaults to the key.
        """
        wanted = [
            {name: cls._kind_and_text(name, data) for name, data in group.items()}
            for group in groups
        ]
        needed = {pair for group in wanted for pair in group.values()}
        with transaction.atomic():
            known = LabelService.find_labels(corpus, needed)
            if needed - set(known):
                # Decide about the label set that the new labels go to. Another
                # request may have given the corpus a different one by now.
                Corpus.objects.select_for_update().get(pk=corpus.pk)
                corpus.refresh_from_db(fields=["label_set"])
                known = LabelService.find_labels(corpus, needed)
            missing = needed - set(known)
            cls.require_right_to_add(user, corpus, needed)
            if missing:
                # This locks the label set, so other uploads wait for this one.
                corpus.ensure_labels_and_labelset(
                    creator_id=user.pk,
                    label_data={
                        f"{kind}:{text}": {**data, "label_type": kind, "text": text}
                        for group, names in zip(groups, wanted)
                        for data, (kind, text) in zip(group.values(), names.values())
                        if (kind, text) not in known
                    },
                )
                known = LabelService.find_labels(corpus, needed)
        return [{name: known[pair] for name, pair in names.items()} for names in wanted]

    @classmethod
    def require_right_to_add(cls, user, corpus, labels: Iterable[KindAndText]) -> None:
        """Raise ``ValueError`` if ``user`` may neither use nor add one of ``labels``.

        ``unavailable_labels`` has the rule. Built-in features are exempt: they
        always have their labels.
        """
        needed = {pair for pair in labels if pair[1] not in BUILT_IN_LABELS}
        unavailable = LabelService.unavailable_labels(user, corpus, needed)
        if unavailable:
            raise ValueError(
                f"The label set of corpus {corpus.pk} does not have these labels, and "
                "this user may not add to it: "
                + ", ".join(sorted({text for _kind, text in unavailable}))
            )

    @staticmethod
    def _kind_and_text(name: str, data: Mapping[str, Any]) -> KindAndText:
        return LabelType(data["label_type"]).value, str(data.get("text") or name)

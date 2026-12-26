"""The labels that imports, worker uploads and agents put on what they create."""

from collections.abc import Iterable, Mapping
from typing import Any

from opencontractserver.annotations.models import AnnotationLabel
from opencontractserver.constants.annotations import BUILT_IN_LABELS
from opencontractserver.corpuses.models import Corpus
from opencontractserver.shared.services.authorization.corpuses import (
    can_extend_labels,
    has_labels_of_its_own,
)
from opencontractserver.shared.services.authorization.roles import is_creator
from opencontractserver.shared.services.base import BaseService
from opencontractserver.types.enums import LabelType

KindAndText = tuple[str, str]


class CorpusLabelService(BaseService):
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
        known = cls._known(corpus, needed)
        if needed - set(known):
            # Worker uploads run as the creator of the corpus. An ethical wall stops
            # that person, not the upload, as long as no other corpus is affected.
            if not is_creator(user, corpus) or not has_labels_of_its_own(corpus):
                cls.require_right_to_add(user, corpus, needed)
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
            known = cls._known(corpus, needed)
        return [{name: known[pair] for name, pair in names.items()} for names in wanted]

    @classmethod
    def require_right_to_add(cls, user, corpus, labels: Iterable[KindAndText]) -> None:
        """Raise ``ValueError`` if the set lacks a label that ``user`` may not add.

        ``can_extend_labels`` has the rule. Built-in features are exempt: they
        always have their labels.
        """
        needed = {pair for pair in labels if pair[1] not in BUILT_IN_LABELS}
        missing = needed - set(cls._known(corpus, needed))
        if missing and not can_extend_labels(user, corpus):
            raise ValueError(
                f"The label set of corpus {corpus.pk} does not have these labels, and "
                "this user may not add to it: "
                + ", ".join(sorted({text for _kind, text in missing}))
            )

    @staticmethod
    def _kind_and_text(name: str, data: Mapping[str, Any]) -> KindAndText:
        return LabelType(data["label_type"]).value, str(data.get("text") or name)

    @staticmethod
    def _known(corpus, needed) -> dict[KindAndText, AnnotationLabel]:
        """The labels of the corpus among ``needed``. The oldest of duplicates wins."""
        if corpus.label_set is None or not needed:
            return {}
        rows = corpus.label_set.annotation_labels.filter(
            label_type__in={kind for kind, _ in needed},
            text__in={text for _, text in needed},
        )
        found = {
            (label.label_type, label.text): label for label in rows.order_by("-pk")
        }
        return {pair: label for pair, label in found.items() if pair in needed}

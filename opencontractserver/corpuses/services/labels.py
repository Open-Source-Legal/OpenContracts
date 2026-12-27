"""The labels that imports, worker uploads and agents put on what they create."""

from collections.abc import Iterable, Mapping
from typing import Any

from django.db import transaction

from opencontractserver.annotations.models import AnnotationLabel
from opencontractserver.constants.annotations import BUILT_IN_LABELS
from opencontractserver.corpuses.models import Corpus
from opencontractserver.shared.services.authorization.corpuses import (
    find_labels,
    has_labels_of_its_own,
    unavailable_labels,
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
        with transaction.atomic():
            known = find_labels(corpus, needed)
            if needed - set(known):
                # Decide about the label set that the new labels go to. Another
                # request may have given the corpus a different one by now.
                Corpus.objects.select_for_update().get(pk=corpus.pk)
                corpus.refresh_from_db(fields=["label_set"])
                known = find_labels(corpus, needed)
            missing = needed - set(known)
            # Worker uploads run as the creator of the corpus. An ethical wall stops
            # that person, not the upload, as long as no other corpus is affected.
            if not is_creator(user, corpus):
                cls.require_right_to_add(user, corpus, needed)
            elif not has_labels_of_its_own(corpus):
                cls.require_right_to_add(user, corpus, missing)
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
                known = find_labels(corpus, needed)
        return [{name: known[pair] for name, pair in names.items()} for names in wanted]

    @classmethod
    def require_right_to_add(cls, user, corpus, labels: Iterable[KindAndText]) -> None:
        """Raise ``ValueError`` if ``user`` may neither use nor add one of ``labels``.

        ``unavailable_labels`` has the rule. Built-in features are exempt: they
        always have their labels.
        """
        needed = {pair for pair in labels if pair[1] not in BUILT_IN_LABELS}
        unavailable = unavailable_labels(user, corpus, needed)
        if unavailable:
            raise ValueError(
                f"The label set of corpus {corpus.pk} does not have these labels, and "
                "this user may not add to it: "
                + ", ".join(sorted({text for _kind, text in unavailable}))
            )

    @staticmethod
    def _kind_and_text(name: str, data: Mapping[str, Any]) -> KindAndText:
        return LabelType(data["label_type"]).value, str(data.get("text") or name)

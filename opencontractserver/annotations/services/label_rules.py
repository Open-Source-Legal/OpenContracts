"""Which labels of a corpus somebody sees, puts on something, and adds.

``LabelService`` has these questions. Who reads and changes a label set is its policy
(``authorization/labels.py``).
"""

from __future__ import annotations

from functools import partial

from django.db.models import Q

from opencontractserver.annotations.models import AnnotationLabel, LabelSet
from opencontractserver.shared.db_utils import MALFORMED_KEY
from opencontractserver.shared.services.authorization.ethical_walls import (
    fence,
    walled,
    walled_rows,
)
from opencontractserver.shared.services.authorization.other_rules import also_decides
from opencontractserver.shared.services.base import BaseService
from opencontractserver.shared.user_can_mixin import resolve_user_for_user_can
from opencontractserver.types.enums import LabelType, PermissionTypes


class LabelRules(BaseService):
    """See the module."""

    @staticmethod
    def supplied_by_label_set(user, label_set_id):
        """Membership lets a corpus supply a label only across unscreened rows."""
        sets = LabelSet.objects.filter(fence(LabelSet, user), pk=label_set_id)
        return Q(included_in_labelset__in=sets) & fence(AnnotationLabel, user)

    @classmethod
    def unscreened_labels(cls, user, source):
        """The labels of a label set or an analyzer, without those behind a wall.

        Reading either shows its labels. A wall around a label takes that one away.
        """
        return cls.checked(
            source.annotation_labels.filter(fence(AnnotationLabel, user)), user
        )

    @classmethod
    def offered_labels(cls, user, corpus):
        """The labels of the set of ``corpus`` that ``user`` may pick, or take along.

        Annotators and readers of the set can use its vocabulary. Other readers of the
        corpus see only the labels they can read independently.
        """
        labels = AnnotationLabel.objects.filter(
            cls.supplied_by_label_set(user, corpus.label_set_id)
        )
        read = PermissionTypes.READ
        if cls.user_has(corpus, user, PermissionTypes.CREATE) or cls.user_has(
            corpus.label_set, user, read
        ):
            return labels
        return labels.filter(pk__in=cls.filter_visible(AnnotationLabel, user))

    @staticmethod
    def without_walled_labels(user, analyzer):
        """The manifest of ``analyzer``, which lists its labels once more by name."""
        hidden = set(
            walled_rows(AnnotationLabel, user)
            .filter(analyzer=analyzer)
            .values_list("text", flat=True)
        )
        if not hidden or not analyzer.manifest:
            return analyzer.manifest
        return {
            key: (
                [label for label in value if label.get("text") not in hidden]
                if key in ("doc_labels", "text_labels")
                else value
            )
            for key, value in analyzer.manifest.items()
        }

    @classmethod
    def shown_by_label_sets(cls, user, labels):
        """The IDs of those of ``labels`` that are in a label set that ``user`` can read."""
        sets = cls.filter_visible(LabelSet, user)
        shown = AnnotationLabel.objects.filter(
            fence(AnnotationLabel, user),
            pk__in=[label.pk for label in labels],
            included_in_labelset__in=sets,
        )
        return set(shown.values_list("pk", flat=True))

    @classmethod
    def can_show(cls, user, corpus, label_set):
        """Whether ``user`` may let a public ``corpus`` show this label set to everyone.

        That is a decision about the set, so READ is not enough. A set that was made
        for the corpus is a part of it. Whoever may only edit another corpus may not
        publish the set of that corpus this way.
        """
        return (
            label_set is None
            or label_set.is_public
            or label_set.corpus_id == corpus.pk
            or cls.has_own_rights(user, label_set, PermissionTypes.UPDATE)
        )

    @classmethod
    def can_extend_labels(cls, user, corpus, *, attempt=True):
        """Adding to the label set edits the set. A corpus that has yet to get one is edited."""
        label_set = corpus.label_set
        target = corpus if label_set is None or label_set.is_default else label_set
        if attempt:
            return not cls.require_permission(target, user, PermissionTypes.UPDATE)
        return cls.user_has(target, user, PermissionTypes.UPDATE)

    @staticmethod
    def find_labels(corpus, wanted):
        """The labels of the set of ``corpus`` among ``wanted``, by type and text.

        The oldest of duplicates wins, as in ``Corpus.ensure_labels_and_labelset``.
        """
        if corpus.label_set is None or not wanted:
            return {}
        rows = corpus.label_set.annotation_labels.filter(
            label_type__in={kind for kind, _ in wanted},
            text__in={text for _, text in wanted},
        )
        found = {
            (label.label_type, label.text): label for label in rows.order_by("-pk")
        }
        return {pair: label for pair, label in found.items() if pair in wanted}

    @classmethod
    def unavailable_labels(cls, user_val, corpus, wanted):
        """Which of ``wanted`` this user may not put on anything in ``corpus``.

        Existing vocabulary can be used without editing the label set. Not so a label
        behind an ethical wall. The set has it already, so it is not added again either.
        """
        user = resolve_user_for_user_can(user_val)
        known = cls.find_labels(corpus, wanted)
        missing = wanted - set(known)
        if missing and cls.can_extend_labels(user, corpus):
            missing = set()
        if known and walled(user, corpus.label_set, PermissionTypes.READ):
            cls.refused(user, corpus.label_set, PermissionTypes.UPDATE)
            return missing | set(known)
        behind_a_wall = walled_rows(AnnotationLabel, user).filter(
            pk__in=[label.pk for label in known.values()]
        )
        hidden = set(behind_a_wall.values_list("pk", flat=True))
        cls.went_without(user, AnnotationLabel, hidden)
        return missing | {pair for pair, label in known.items() if label.pk in hidden}

    @classmethod
    def can_ensure_label(cls, user, corpus, text, kind):
        """``unavailable_labels`` for one label. ``kind`` is its type."""
        wanted = {(LabelType(kind).value, text)}
        return not cls.unavailable_labels(user, corpus, wanted)

    @classmethod
    def can_use_label(cls, user, corpus, label_pk):
        """Allow a readable label or one supplied by the authorized corpus."""
        allowed = cls.by_own_rights(AnnotationLabel, user)
        if corpus is not None and corpus.label_set_id is not None:
            allowed |= cls.supplied_by_label_set(user, corpus.label_set_id)
        try:
            found = AnnotationLabel.objects.filter(allowed, pk=label_pk).exists()
        except MALFORMED_KEY:
            return False
        if not found:
            cls.went_without(user, AnnotationLabel, [label_pk])
        return found


also_decides(
    "corpuses.Corpus",
    "add labels to its label set",
    "annotations/services/label_rules.py::can_extend_labels",
    partial(LabelRules.can_extend_labels, attempt=False),
)

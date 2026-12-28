"""What a corpus does for its label set. Rights on the set itself count as well.

A public corpus shows its label set, and the labels in it, to its readers. This
adds READ for as long as the corpus is public. It never adds a write right.

A set that was made for one corpus (``LabelSet.corpus``) follows that corpus for as
long as the corpus uses it: whoever may read or edit the corpus may do the same to
the set.

An ethical wall around the corpus or the label set still applies to both.
"""

from django.db.models import Exists, F, OuterRef, Q

from opencontractserver.annotations.models import AnnotationLabel, LabelSet
from opencontractserver.corpuses.models import Corpus
from opencontractserver.shared.request_memo import deciding
from opencontractserver.types.enums import PermissionTypes

from .actions import VERBS
from .ethical_walls import fence, walled, walled_rows
from .standard import authorized, authorized_rows, can_access

FOLLOWS_CORPUS = (PermissionTypes.READ, PermissionTypes.UPDATE, PermissionTypes.EDIT)


def supplied_by_label_set(user, label_set_id):
    """Membership lets a corpus supply a label only across unscreened rows."""
    sets = LabelSet.objects.filter(fence(LabelSet, user), pk=label_set_id)
    return Q(included_in_labelset__in=sets) & fence(AnnotationLabel, user)


def unscreened_labels(user, source):
    """The labels of a label set or an analyzer, without those behind a wall.

    Reading either shows its labels. A wall around a label takes that one away.
    """
    return source.annotation_labels.filter(fence(AnnotationLabel, user))


def offered_labels(user, corpus):
    """The labels of the set of ``corpus`` that ``user`` may pick, or take along.

    Annotators and readers of the set can use its vocabulary. Other readers of the
    corpus see only the labels they can read independently.
    """
    labels = AnnotationLabel.objects.filter(
        supplied_by_label_set(user, corpus.label_set_id)
    )
    if corpus.user_can(user, PermissionTypes.CREATE) or corpus.label_set.user_can(
        user, PermissionTypes.READ
    ):
        return labels
    return labels.filter(pk__in=AnnotationLabel.objects.visible_to_user(user))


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


def label_sets(user, action):
    """The condition for the label sets on which ``user`` may do ``action``."""
    allowed = authorized(LabelSet, user, action)
    if action in FOLLOWS_CORPUS:
        corpuses = authorized_rows(Corpus, user, action)
        through_corpus = Q(corpus__in=corpuses, corpus__label_set=F("pk"))
        allowed |= through_corpus & fence(LabelSet, user, action)
    return allowed


def can_access_label_set(user, label_set, action, **options):
    """The same rule for one loaded row."""
    if can_access(user, label_set, action, **options):
        return True
    return (
        action in FOLLOWS_CORPUS
        and label_set.corpus is not None
        and label_set.corpus.label_set_id == label_set.pk
        and not walled(user, label_set, action)
        and label_set.corpus.user_can(user, action, **options)
    )


@deciding()
def rights_on_labels(user, labels):
    """What ``user`` may do to each label through the label sets that it is in.

    Maps the IDs of the labels to action names as in ``VERBS``. One query.
    """
    memberships = AnnotationLabel.included_in_labelsets.through.objects.filter(
        annotationlabel_id=OuterRef("pk")
    )
    rows = AnnotationLabel.objects.filter(pk__in=[label.pk for label in labels])
    allowed = rows.values_list(
        "pk",
        *(
            Exists(
                memberships.filter(
                    labelset__in=LabelSet.objects.filter(label_sets(user, action))
                )
            )
            for action in VERBS
        ),
    )
    return {
        pk: {verb for verb, held in zip(VERBS.values(), answers) if held}
        for pk, *answers in allowed
    }


def can_show(user, corpus, label_set):
    """Whether ``user`` may let a public ``corpus`` show this label set to everyone.

    That is a decision about the set, so READ is not enough. A set that was made
    for the corpus is a part of it. Whoever may only edit another corpus may not
    publish the set of that corpus this way.
    """
    return (
        label_set is None
        or label_set.is_public
        or label_set.corpus_id == corpus.pk
        or can_access(user, label_set, PermissionTypes.UPDATE)
    )

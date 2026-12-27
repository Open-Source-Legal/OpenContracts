"""What a corpus does for its label set. Rights on the set itself count as well.

A public corpus shows its label set, and the labels in it, to its readers. This
adds READ for as long as the corpus is public. It never adds a write right.

A set that was made for one corpus (``LabelSet.corpus``) follows that corpus for as
long as the corpus uses it: whoever may read or edit the corpus may do the same to
the set.

An ethical wall around the corpus or the label set still applies to both.
"""

from django.db.models import Exists, F, OuterRef, Q

from opencontractserver.shared.request_memo import deciding
from opencontractserver.types.enums import PermissionTypes

from .actions import VERBS
from .ethical_walls import fence, scope_fence, walled, walled_rows

FOLLOWS_CORPUS = (PermissionTypes.READ, PermissionTypes.UPDATE, PermissionTypes.EDIT)


def supplied_by_label_set(user, label_set_id):
    """Membership lets a corpus supply a label only across unscreened rows."""
    from opencontractserver.annotations.models import AnnotationLabel, LabelSet

    sets = LabelSet.objects.filter(fence(LabelSet, user), pk=label_set_id)
    return Q(included_in_labelset__in=sets) & fence(AnnotationLabel, user)


def unscreened_labels(user, source):
    """The labels of a label set or an analyzer, without those behind a wall.

    Reading either shows its labels. A wall around a label takes that one away.
    """
    from opencontractserver.annotations.models import AnnotationLabel

    return source.annotation_labels.filter(fence(AnnotationLabel, user))


def offered_labels(user, corpus, *, request=None):
    """The labels of the set of ``corpus`` that ``user`` may pick, or take along.

    Annotators and readers of the set can use its vocabulary. Other readers of the
    corpus see only the labels they can read independently.
    """
    from opencontractserver.annotations.models import AnnotationLabel

    labels = AnnotationLabel.objects.filter(
        supplied_by_label_set(user, corpus.label_set_id)
    )
    if corpus.user_can(
        user, PermissionTypes.CREATE, request=request
    ) or corpus.label_set.user_can(user, PermissionTypes.READ, request=request):
        return labels
    return labels.filter(pk__in=AnnotationLabel.objects.visible_to_user(user))


def without_walled_labels(user, analyzer):
    """The manifest of ``analyzer``, which lists its labels once more by name."""
    from opencontractserver.annotations.models import AnnotationLabel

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


def shown_label_sets(user):
    """The IDs of the label sets that public corpuses show to ``user``."""
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.shared.db_utils import without_tree_walk

    corpuses = Corpus.objects.filter(
        fence(Corpus, user),
        scope_fence(user, label_set="label_set"),
        is_public=True,
        label_set__isnull=False,
    )
    return without_tree_walk(corpuses).values_list("label_set_id", flat=True)


def label_sets(user, action):
    """The condition for the label sets on which ``user`` may do ``action``."""
    from opencontractserver.annotations.models import LabelSet
    from opencontractserver.corpuses.models import Corpus

    from .standard import authorized, authorized_rows

    allowed = authorized(LabelSet, user, action)
    if action in FOLLOWS_CORPUS:
        corpuses = authorized_rows(Corpus, user, action)
        through_corpus = Q(corpus__in=corpuses, corpus__label_set=F("pk"))
        allowed |= through_corpus & fence(LabelSet, user, action)
    return allowed


def can_access_label_set(user, label_set, action, **options):
    """The same rule for one loaded row."""
    from .standard import can_access

    if can_access(user, label_set, action, **options):
        return True
    return (
        action in FOLLOWS_CORPUS
        and label_set.corpus is not None
        and label_set.corpus.label_set_id == label_set.pk
        and not walled(user, label_set, action, request=options.get("request"))
        and label_set.corpus.user_can(user, action, **options)
    )


@deciding()
def rights_on_labels(user, labels):
    """What ``user`` may do to each label through the label sets that it is in.

    Maps the IDs of the labels to action names as in ``VERBS``. One query.
    """
    from opencontractserver.annotations.models import AnnotationLabel, LabelSet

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


def can_show(user, corpus, label_set, *, request=None):
    """Whether ``user`` may let a public ``corpus`` show this label set to everyone.

    That is a decision about the set, so READ is not enough. A set that was made
    for the corpus is a part of it. Whoever may only edit another corpus may not
    publish the set of that corpus this way.
    """
    from .standard import can_access

    return (
        label_set is None
        or label_set.is_public
        or label_set.corpus_id == corpus.pk
        or can_access(user, label_set, PermissionTypes.UPDATE, request=request)
    )


def shown_by_public_corpus(model, user):
    """The condition for label sets or labels that are shown. None for other models."""
    if model._meta.app_label != "annotations":
        return None
    if model._meta.model_name == "labelset":
        return Exists(shown_label_sets(user).filter(label_set_id=OuterRef("pk")))
    if model._meta.model_name == "annotationlabel":
        memberships = model.included_in_labelsets.through.objects
        return Exists(
            memberships.filter(
                annotationlabel_id=OuterRef("pk"),
                labelset_id__in=shown_label_sets(user),
            )
        )
    return None


def is_shown_by_public_corpus(user, instance):
    """The same rule for one loaded row."""
    shown = shown_by_public_corpus(type(instance), user)
    if shown is None or instance.pk is None:
        return False
    return type(instance)._base_manager.filter(Q(shown), pk=instance.pk).exists()

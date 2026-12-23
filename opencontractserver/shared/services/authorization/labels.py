"""A public corpus shows its label set, and the labels in it, to its readers.

This adds READ for as long as the corpus is public. It never adds a write right,
and an ethical wall around the corpus or the label set still applies.
"""

from django.db.models import Exists, OuterRef, Q

from .ethical_walls import fence, scope_fence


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

"""A public corpus shows its label set, and the labels in it, to its readers.

This adds READ for as long as the corpus is public. It never adds a write right,
and an ethical wall around the corpus or the label set still applies.
"""

from django.db.models import Q

from opencontractserver.shared.db_utils import without_tree_walk

from .ethical_walls import fence


def _shown_label_sets(user):
    """IDs of the label sets of public corpuses the user is not walled off from."""
    from opencontractserver.corpuses.models import Corpus

    corpuses = Corpus.objects.filter(
        fence(Corpus, user), is_public=True, label_set__isnull=False
    )
    return without_tree_walk(corpuses).values("label_set_id")


def shown_by_public_corpus(model, user):
    """``Q`` for the label sets or labels a public corpus shows. None for the rest."""
    if model._meta.app_label == "annotations":
        if model._meta.model_name == "labelset":
            return Q(pk__in=_shown_label_sets(user))
        if model._meta.model_name == "annotationlabel":
            members = model.included_in_labelsets.through.objects.filter(
                labelset_id__in=_shown_label_sets(user)
            )
            return Q(pk__in=members.values("annotationlabel_id"))
    return None


def is_shown_by_public_corpus(user, instance):
    """The same rule for one loaded row."""
    shown = shown_by_public_corpus(type(instance), user)
    if shown is None or instance.pk is None:
        return False
    return type(instance)._base_manager.filter(shown, pk=instance.pk).exists()

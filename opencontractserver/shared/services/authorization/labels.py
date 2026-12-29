"""Label sets and their labels: who reads, uses, extends and changes them.

What a public corpus shows to visitors is in ``standard.py::shown_by_public_corpus``,
because it is a part of READ on a label. Renaming and deleting one is for its author, see
``annotations/services/label_service.py``.

A corpus does something for its label set. Rights on the set itself count as well.

A public corpus shows its label set, and the labels in it, to its readers. This
adds READ for as long as the corpus is public. It never adds a write right.

A set that was made for one corpus (``LabelSet.corpus``) follows that corpus for as
long as the corpus uses it: whoever may read or edit the corpus may do the same to
the set.

An ethical wall around the corpus or the label set still applies to both.
"""

from django.db.models import Exists, F, OuterRef, Q

from opencontractserver.annotations.models import (
    Annotation,
    AnnotationLabel,
    LabelSet,
    Relationship,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import (
    Document,
    DocumentPath,
    DocumentRelationship,
)
from opencontractserver.shared.request_memo import deciding
from opencontractserver.shared.user_can_mixin import resolve_user_for_user_can
from opencontractserver.types.enums import LabelType
from opencontractserver.types.enums import PermissionTypes as P

from . import MALFORMED_KEY, log_denial, log_unseen, may
from .actions import VERBS
from .annotations import copies_outside
from .ethical_walls import fence, walled, walled_rows
from .sources import source_visible
from .standard import authorized, authorized_rows, can_access, readable

FOLLOWS_CORPUS = (P.READ, P.UPDATE, P.EDIT)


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
    if corpus.user_can(user, P.CREATE) or corpus.label_set.user_can(user, P.READ):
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


def can_access_label_set(user, label_set, action):
    """The same rule for one loaded row."""
    if can_access(user, label_set, action):
        return True
    return (
        action in FOLLOWS_CORPUS
        and label_set.corpus is not None
        and label_set.corpus.label_set_id == label_set.pk
        and not walled(user, label_set, action)
        and label_set.corpus.user_can(user, action)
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
        or can_access(user, label_set, P.UPDATE)
    )


def has_labels_of_its_own(corpus):
    """Whether a new label changes this corpus alone.

    A corpus without a set, or with the default one, gets a set of its own for new
    labels (``Corpus.ensure_labels_and_labelset``).
    """
    label_set = corpus.label_set
    if label_set is None or label_set.is_default:
        return True
    others = label_set.used_by_corpuses.exclude(pk=corpus.pk)
    return label_set.corpus_id == corpus.pk and not others.exists()


def can_extend_labels(user, corpus, *, attempt=True):
    """Adding to the label set edits the set. A corpus that has yet to get one is edited."""
    label_set = corpus.label_set
    target = corpus if label_set is None or label_set.is_default else label_set
    return may(user, target, P.UPDATE, attempt)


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
    found = {(label.label_type, label.text): label for label in rows.order_by("-pk")}
    return {pair: label for pair, label in found.items() if pair in wanted}


def unavailable_labels(user_val, corpus, wanted):
    """Which of ``wanted`` this user may not put on anything in ``corpus``.

    Existing vocabulary can be used without editing the label set. Not so a label
    behind an ethical wall. The set has it already, so it is not added again either.
    """
    user = resolve_user_for_user_can(user_val)
    known = find_labels(corpus, wanted)
    missing = wanted - set(known)
    if missing and can_extend_labels(user, corpus):
        missing = set()
    if known and walled(user, corpus.label_set, P.READ):
        log_denial(user, corpus.label_set, P.UPDATE)
        return missing | set(known)
    behind_a_wall = walled_rows(AnnotationLabel, user).filter(
        pk__in=[label.pk for label in known.values()]
    )
    hidden = set(behind_a_wall.values_list("pk", flat=True))
    log_unseen(user, AnnotationLabel, hidden)
    return missing | {pair for pair, label in known.items() if label.pk in hidden}


def can_ensure_label(user, corpus, text, kind):
    """``unavailable_labels`` for one label. ``kind`` is its type."""
    wanted = {(LabelType(kind).value, text)}
    return not unavailable_labels(user, corpus, wanted)


def can_use_label(user, corpus, label_pk):
    """Allow a readable label or one supplied by the authorized corpus."""
    allowed = readable(AnnotationLabel, user)
    if corpus is not None and corpus.label_set_id is not None:
        allowed |= supplied_by_label_set(user, corpus.label_set_id)
    try:
        found = AnnotationLabel.objects.filter(allowed, pk=label_pk).exists()
    except MALFORMED_KEY:
        return False
    if not found:
        log_unseen(user, AnnotationLabel, [label_pk])
    return found


def label_reaches_beyond(user, label, action):
    """Whether ``action`` on a label also acts on something the user may not touch.

    That is a label set they cannot update, or a row that carries the label. A
    new name or color takes UPDATE on the row's corpus. Parser output shows in
    every copy of its document, so there it takes UPDATE on each copy, or on the
    corpus that copy is in. Deleting a label deletes the row, so it takes the
    same rights as deleting that row.
    """
    editable = LabelSet.objects.filter(label_sets(user, P.UPDATE))
    if label.included_in_labelsets.exclude(pk__in=editable.values("pk")).exists():
        return True
    documents = authorized_rows(Document, user, action)
    corpuses = authorized_rows(Corpus, user, action)
    in_corpus = Q(corpus__in=corpuses.without_tree_fields())
    in_scope = in_corpus | Q(corpus__isnull=True)
    own = in_scope & Q(structural=False, document__in=documents)
    own &= source_visible(user, action)
    own_links = in_scope & Q(source_document__in=documents)
    own_links &= Q(target_document__in=documents)
    if action == P.UPDATE:
        paths = DocumentPath.objects.filter(
            document_id=OuterRef("pk"), corpus__in=corpuses.without_tree_fields()
        )
        foreign_copies = copies_outside(Q(pk__in=documents) | Q(Exists(paths)))
        own |= in_corpus | (Q(structural_set__isnull=False) & ~Exists(foreign_copies))
        own_links |= in_corpus
    return any(
        model.objects.filter(**{field: label}).exclude(allowed).exists()
        for model, field, allowed in (
            (Annotation, "annotation_label", own),
            (Relationship, "relationship_label", own),
            (DocumentRelationship, "annotation_label", own_links),
        )
    )

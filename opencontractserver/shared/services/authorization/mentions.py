"""Mention discovery requires contribution rights on private resources."""

from django.db.models import Q

from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.types.enums import PermissionTypes as P

from . import ethical_walls
from .standard import grant_ids, readable, readable_rows


def _writable(user, model):
    """What ``user`` can read, and was also granted the right to work on."""
    granted = Q()
    for action in (P.CREATE, P.UPDATE, P.DELETE):
        ids = [
            Q(pk__in=grant_ids(model, user, groups=groups, action=action))
            for groups in (False, True)
        ]
        granted |= (ids[0] | ids[1]) & ethical_walls.fence(model, user, action)
    return without_tree_walk(model.objects.filter(readable(model, user) & granted))


def mentionable_corpuses(user):
    from opencontractserver.corpuses.models import Corpus

    if user.is_anonymous:
        return Corpus.objects.none()
    allowed = Q(creator=user) | Q(pk__in=_writable(user, Corpus)) | Q(is_public=True)
    return Corpus.objects.filter(allowed, ethical_walls.fence(Corpus, user)).distinct()


def mentionable_documents(user):
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document, DocumentPath

    if user.is_anonymous:
        return Document.objects.none()

    paths = DocumentPath.objects.filter(is_current=True, is_deleted=False)

    def in_corpuses(corpuses):
        return Q(pk__in=paths.filter(corpus__in=corpuses).values("document_id"))

    standalone = ~Q(pk__in=paths.values("document_id"))
    readable_parent = in_corpuses(readable_rows(Corpus, user))
    allowed = (
        Q(creator=user)
        | Q(pk__in=_writable(user, Document))
        | in_corpuses(_writable(user, Corpus))
        | (Q(is_public=True) & (standalone | readable_parent))
    )
    # A corpus's shared memory is not a document anyone refers to.
    return Document.objects.filter(
        allowed,
        ethical_walls.fence(Document, user),
        memory_for_corpus__isnull=True,
    ).distinct()

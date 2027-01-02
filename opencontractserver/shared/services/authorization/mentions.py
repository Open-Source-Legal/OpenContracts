"""Mention discovery requires contribution rights on private resources."""

from django.db.models import Q

from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.types.enums import PermissionTypes as P

from . import ethical_walls
from .standard import by_own_rights, grant_ids, rows_by_own_rights


def _writable(user, model):
    """What ``user`` can read, and created or was granted the right to work on."""
    works_on = Q(creator=user)
    for action in (P.CREATE, P.UPDATE, P.DELETE):
        ids = [
            Q(pk__in=grant_ids(model, user, groups=groups, action=action))
            for groups in (False, True)
        ]
        works_on |= (ids[0] | ids[1]) & ethical_walls.fence(model, user, action)
    return without_tree_walk(
        model.objects.filter(by_own_rights(model, user) & works_on)
    )


def mentionable_corpuses(user):
    if user.is_anonymous:
        return Corpus.objects.none()
    allowed = Q(pk__in=_writable(user, Corpus)) | Q(is_public=True)
    return Corpus.objects.filter(allowed, ethical_walls.fence(Corpus, user))


def mentionable_documents(user):
    if user.is_anonymous:
        return Document.objects.none()

    paths = DocumentPath.objects.live()

    def in_corpuses(corpuses):
        return Q(pk__in=paths.filter(corpus__in=corpuses).values("document_id"))

    standalone = ~Q(pk__in=paths.values("document_id"))
    readable_parent = in_corpuses(rows_by_own_rights(Corpus, user))
    allowed = (
        Q(pk__in=_writable(user, Document))
        | in_corpuses(_writable(user, Corpus))
        | (Q(is_public=True) & (standalone | readable_parent))
    )
    # A corpus's shared memory is not a document anyone refers to.
    return Document.objects.filter(
        allowed,
        ethical_walls.fence(Document, user),
        memory_for_corpus__isnull=True,
    )

"""What somebody may mention in a message. That takes the right to work on something private."""

from __future__ import annotations

from django.db.models import Q

from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.shared.services.authorization.ethical_walls import fence
from opencontractserver.shared.services.base import BaseService
from opencontractserver.types.enums import PermissionTypes


class MentionService(BaseService):
    """Finding what to mention."""

    @classmethod
    def corpuses(cls, user):
        if user.is_anonymous:
            return Corpus.objects.none()
        allowed = Q(pk__in=cls._writable(user, Corpus)) | Q(is_public=True)
        return Corpus.objects.filter(allowed, fence(Corpus, user))

    @classmethod
    def documents(cls, user):
        if user.is_anonymous:
            return Document.objects.none()

        paths = DocumentPath.objects.live()

        def in_corpuses(corpuses):
            return Q(pk__in=paths.filter(corpus__in=corpuses).values("document_id"))

        standalone = ~Q(pk__in=paths.values("document_id"))
        readable = without_tree_walk(cls.filter_visible(Corpus, user))
        allowed = (
            Q(pk__in=cls._writable(user, Document))
            | in_corpuses(cls._writable(user, Corpus))
            | (Q(is_public=True) & (standalone | in_corpuses(readable)))
        )
        # A corpus's shared memory is not a document anyone refers to.
        return Document.objects.filter(
            allowed,
            fence(Document, user),
            memory_for_corpus__isnull=True,
        )

    @classmethod
    def _writable(cls, user, model):
        """What ``user`` can read, and created or was granted the right to work on."""
        works_on = Q(creator=user)
        for action in (
            PermissionTypes.CREATE,
            PermissionTypes.UPDATE,
            PermissionTypes.DELETE,
        ):
            works_on |= cls.by_own_rights(model, user, action)
        readable = cls.by_own_rights(model, user)
        return without_tree_walk(model.objects.filter(readable & works_on))

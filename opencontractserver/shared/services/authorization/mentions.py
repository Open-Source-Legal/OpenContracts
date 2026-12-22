"""Mention discovery requires contribution rights on private resources."""

from django.db.models import Q
from walls.shortcuts import get_objects_for_user

from opencontractserver.types.enums import PermissionTypes

from . import ethical_walls


def _writable(user, model):
    app, name = model._meta.app_label, model._meta.model_name
    return get_objects_for_user(
        user,
        [f"{app}.{verb}_{name}" for verb in ("create", "update", "remove")],
        klass=model,
        any_perm=True,
        accept_global_perms=False,
        with_superuser=False,
    )


def mentionable_corpuses(user):
    from opencontractserver.corpuses.models import Corpus

    if user.is_anonymous:
        return Corpus.objects.none()
    allowed = Q(creator=user) | Q(pk__in=_writable(user, Corpus)) | Q(is_public=True)
    return Corpus.objects.filter(
        ethical_walls.fenced(allowed, Corpus, user, PermissionTypes.READ)
    ).distinct()


def mentionable_documents(user):
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document, DocumentPath

    if user.is_anonymous:
        return Document.objects.none()

    paths = DocumentPath.objects.filter(is_current=True, is_deleted=False)

    def in_corpuses(corpuses):
        return Q(pk__in=paths.filter(corpus__in=corpuses).values("document_id"))

    standalone = ~Q(pk__in=paths.values("document_id"))
    readable_parent = in_corpuses(Corpus.objects.visible_to_user(user))
    allowed = (
        Q(creator=user)
        | Q(pk__in=_writable(user, Document))
        | in_corpuses(_writable(user, Corpus))
        | (Q(is_public=True) & (standalone | readable_parent))
    )
    # A corpus's shared memory is not a document anyone refers to.
    return Document.objects.filter(
        ethical_walls.fenced(allowed, Document, user, PermissionTypes.READ),
        memory_for_corpus__isnull=True,
    ).distinct()

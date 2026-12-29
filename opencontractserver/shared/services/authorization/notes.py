"""Notes and feedback: read like annotations, but their authors keep them."""

from django.db.models import Exists, OuterRef, Q

from opencontractserver.annotations.models import Annotation, Note
from opencontractserver.documents.models import Document
from opencontractserver.shared.user_can_mixin import resolve_user_for_user_can
from opencontractserver.types.enums import PermissionTypes as P

from . import ethical_walls
from .annotation_rights import PARENTS
from .annotations import copies_outside, readable_parents
from .roles import is_creator
from .standard import readable, readable_rows


def readable_notes(user):
    allowed = readable_parents(user)
    if getattr(user, "is_authenticated", False):
        # Authors keep their own notes, but not inside a walled-off matter.
        allowed |= Q(creator=user) & ethical_walls.scope_fence(user, **PARENTS)
    else:
        allowed &= Q(is_public=True)
    return allowed & ethical_walls.fence(Note, user)


def note_revisions(rows, user):
    return rows.filter(note__in=Note.objects.filter(readable_notes(user)))


def can_access_note(user, note, action):
    user = resolve_user_for_user_can(user)
    if user is None:
        return False
    if ethical_walls.walled(user, note, action):
        return False
    if user.is_authenticated and is_creator(user, note):
        # A legal hold on the document or corpus leaves READ, and nothing else.
        return not ethical_walls.scope_walled(user, note, action, **PARENTS)
    if action == P.READ:
        return type(note).objects.filter(readable_notes(user), pk=note.pk).exists()
    if not user.is_authenticated:
        return False
    # Note writes deliberately do not inherit the corpus open-comment option.
    if note.document_id is None:
        return False
    return all(
        parent.user_can(user, action)
        for parent in (note.document, note.corpus)
        if parent is not None
    )


def readable_feedback(model, user):
    """Its own rights, or READ on the annotation. Keep that lookup correlated.

    All copies of a file share its parser output, and a review of that does not say on
    which copy it was written. So it shows only to people with READ on each of them.
    """
    document = readable_rows(Document, user).filter(pk=OuterRef("pk"))
    annotation = Annotation.objects.visible_to_user(user).filter(
        Q(document__isnull=False) | ~Exists(copies_outside(Q(Exists(document)))),
        pk=OuterRef("commented_annotation_id"),
    )
    return readable(model, user) | Exists(annotation)

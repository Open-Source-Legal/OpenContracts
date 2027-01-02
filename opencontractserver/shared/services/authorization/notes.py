"""Notes and feedback: read like annotations, but their authors keep them."""

from django.db.models import Exists, OuterRef, Q

from opencontractserver.annotations.models import Annotation, Note
from opencontractserver.documents.models import Document
from opencontractserver.types.enums import PermissionTypes as P

from . import ethical_walls
from .annotation_rights import PARENTS
from .annotations import copies_outside, readable_parents
from .rules import AUTHOR, SIGNED_IN, Unwalled, Via, via_any
from .standard import by_own_rights, rows_by_own_rights

# Authors keep their notes. A legal hold on the document or corpus leaves READ, and nothing
# else.
_KEEPS = AUTHOR & Unwalled(**PARENTS)

# For others the document and the corpus decide. That the corpus is open to comments makes
# no difference here.
CHANGES = SIGNED_IN & (_KEEPS | (Via("document") & via_any("corpus")))


def readable_notes(user):
    allowed = readable_parents(user)
    if getattr(user, "is_authenticated", False):
        # Authors keep their own notes, but not inside a walled-off matter.
        allowed |= _KEEPS.where(Note, user, P.READ)
    else:
        allowed &= Q(is_public=True)
    return allowed & ethical_walls.fence(Note, user)


def note_revisions(rows, user):
    return rows.filter(note__in=Note.objects.filter(readable_notes(user)))


def can_read_note(user, note):
    """``readable_notes`` for one loaded note, which its author keeps."""
    if _KEEPS.allows(user, note, P.READ):
        return True
    return type(note).objects.filter(readable_notes(user), pk=note.pk).exists()


def readable_feedback(model, user):
    """Its own rights, or READ on the annotation. Keep that lookup correlated.

    All copies of a file share its parser output, and a review of that does not say on
    which copy it was written. So it shows only to people with READ on each of them.
    """
    document = rows_by_own_rights(Document, user).filter(pk=OuterRef("pk"))
    annotation = Annotation.objects.visible_to_user(user).filter(
        Q(document__isnull=False) | ~Exists(copies_outside(Q(Exists(document)))),
        pk=OuterRef("commented_annotation_id"),
    )
    return by_own_rights(model, user) | Exists(annotation)

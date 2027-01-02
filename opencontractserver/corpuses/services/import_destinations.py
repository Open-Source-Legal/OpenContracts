"""Where somebody may import documents, and with which annotations and labels."""

from __future__ import annotations

from functools import partial

from opencontractserver.annotations.models import DOC_TYPE_LABEL, TOKEN_LABEL
from opencontractserver.annotations.services.label_rules import LabelRules
from opencontractserver.corpuses.models import Corpus
from opencontractserver.shared.services.authorization.other_rules import also_decides
from opencontractserver.shared.services.base import BaseService
from opencontractserver.types.enums import PermissionTypes


class ImportDestinationService(BaseService):
    """The corpuses that somebody may import into."""

    @classmethod
    def destinations(cls, user, *, annotated=False):
        """A document upload edits the corpus. Importing annotations also needs CREATE."""
        if not user.is_authenticated or not user.is_active:
            return Corpus.objects.none()
        rows = Corpus.objects.filter(
            cls.by_own_rights(Corpus, user, PermissionTypes.UPDATE)
        )
        if annotated:
            rows = rows.filter(cls.by_own_rights(Corpus, user, PermissionTypes.CREATE))
        return rows

    @classmethod
    def destination(cls, user, corpus_id, *, annotated=False):
        """One of them, or ``Corpus.DoesNotExist``."""
        rows = cls.destinations(user, annotated=annotated)
        return cls.one_of(rows, corpus_id, user, PermissionTypes.UPDATE, required=True)

    @classmethod
    def personal_destination(cls, user):
        """The personal corpus of ``user``, for what names no other.

        ``Corpus.DoesNotExist`` if a wall or a legal hold keeps them from adding to it.
        """
        corpus = Corpus.get_or_create_personal_corpus(user)
        if cls.require_permission(corpus, user, PermissionTypes.UPDATE):
            raise Corpus.DoesNotExist("Nothing can be added to the personal corpus.")
        return corpus

    @classmethod
    def annotated_destination(cls, user, corpus_id, data):
        """Authorize the document, its annotations and any additions to the label set."""
        rows = cls.destinations(user, annotated=True).select_related("label_set")
        corpus = cls.one_of(rows, corpus_id, user, PermissionTypes.UPDATE)
        if corpus is None or corpus.label_set is None:
            return None

        # Existing vocabulary is available through the corpus. Extending a
        # potentially shared label set needs authority on the set itself.
        wanted = {
            (label.get("label_type") or kind, label.get("text") or name)
            for kind, key in (
                (TOKEN_LABEL, "text_labels"),
                (DOC_TYPE_LABEL, "doc_labels"),
            )
            for name, label in data.get(key, {}).items()
        }
        return None if LabelRules.unavailable_labels(user, corpus, wanted) else corpus

    @classmethod
    def may_still_annotate(cls, user, corpus_id):
        """For a job that adds annotations to a corpus some time after the import: rights can
        go while it waits."""
        corpuses = cls.destinations(user, annotated=True)
        if corpuses.filter(pk=corpus_id).exists():
            return True
        cls.refused(user, Corpus, PermissionTypes.CREATE, pk=corpus_id)
        return False


def _imports(user, corpus, *, annotated: bool = False) -> bool:
    corpuses = ImportDestinationService.destinations(user, annotated=annotated)
    return corpuses.filter(pk=corpus.pk).exists()


also_decides(
    "corpuses.Corpus",
    "upload to it",
    "corpuses/services/import_destinations.py::destinations",
    _imports,
)
also_decides(
    "corpuses.Corpus",
    "upload to it with annotations",
    "corpuses/services/import_destinations.py::destinations",
    partial(_imports, annotated=True),
)

"""Where somebody may import documents, and with which annotations and labels."""

from opencontractserver.annotations.models import DOC_TYPE_LABEL, TOKEN_LABEL
from opencontractserver.corpuses.models import Corpus
from opencontractserver.shared.audit_actor import acting_with
from opencontractserver.types.enums import PermissionTypes

from . import may, one_of, refused
from .ethical_walls import applies, walled
from .labels import unavailable_labels
from .standard import by_own_rights


def import_destinations(user, *, annotated=False):
    """A document upload edits the corpus. Importing annotations also needs CREATE."""
    if not user.is_authenticated or not user.is_active:
        return Corpus.objects.none()
    rows = Corpus.objects.filter(by_own_rights(Corpus, user, PermissionTypes.UPDATE))
    if annotated:
        rows = rows.filter(by_own_rights(Corpus, user, PermissionTypes.CREATE))
    return rows


def may_still_annotate(user, corpus_id):
    """For a job that adds annotations to a corpus some time after the import: rights can
    go while it waits."""
    corpuses = import_destinations(user, annotated=True)
    if corpuses.filter(pk=corpus_id).exists():
        return True
    refused(user, Corpus, PermissionTypes.CREATE, pk=corpus_id)
    return False


def import_destination(user, corpus_id, *, annotated=False):
    """One of them, or ``Corpus.DoesNotExist``."""
    rows = import_destinations(user, annotated=annotated)
    return one_of(rows, corpus_id, user, PermissionTypes.UPDATE, required=True)


def personal_destination(user):
    """The personal corpus of ``user``, for what names no other.

    ``Corpus.DoesNotExist`` if a wall or a legal hold keeps them from adding to it.
    """
    corpus = Corpus.get_or_create_personal_corpus(user)
    if not may(user, corpus, PermissionTypes.UPDATE):
        raise Corpus.DoesNotExist("Nothing can be added to the personal corpus.")
    return corpus


def annotated_import_target(user, corpus_id, data):
    """Authorize the document, its annotations and any additions to the label set."""
    rows = import_destinations(user, annotated=True).select_related("label_set")
    corpus = one_of(rows, corpus_id, user, PermissionTypes.UPDATE)
    if corpus is None or corpus.label_set is None:
        return None

    # Existing vocabulary is available through the corpus. Extending a
    # potentially shared label set needs authority on the set itself.
    wanted = {
        (label.get("label_type") or kind, label.get("text") or name)
        for kind, key in ((TOKEN_LABEL, "text_labels"), (DOC_TYPE_LABEL, "doc_labels"))
        for name, label in data.get(key, {}).items()
    }
    return None if unavailable_labels(user, corpus, wanted) else corpus


def worker_may(token, action):
    """Whether a worker may use its ``CorpusAccessToken`` for ``action`` in the corpus.

    The token is all it needs. But a wall around the corpus stops the account of the
    worker like any other, and a legal hold stops everyone. Walls around the owner of the
    corpus do not count (``ethical_walls.py::_whose``).
    """
    worker = token.worker_account.user
    if not applies(worker, Corpus, action) or not walled(worker, token.corpus, action):
        return True
    with acting_with(token):
        refused(worker, token.corpus, action)
    return False

from typing import TYPE_CHECKING

from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services import CorpusService
from opencontractserver.tasks import fork_corpus
from opencontractserver.utils.corpus_collector import collect_corpus_objects

if TYPE_CHECKING:
    from opencontractserver.users.models import User


def build_fork_corpus_task(corpus_pk_to_fork: str, user: "User"):
    """
    Build a Celery task to fork a corpus.

    This collects all necessary IDs and creates a new corpus shell,
    then returns a Celery task signature ready to be executed.

    Args:
        corpus_pk_to_fork: Primary key of the corpus to fork
        user: User who will own the forked corpus

    Returns:
        Celery task signature for fork_corpus
    """
    source_corpus = Corpus.objects.get(pk=corpus_pk_to_fork)

    # Collect all object IDs using the shared collector
    collected = collect_corpus_objects(source_corpus, include_metadata=True)

    corpus_clone = CorpusService.create_fork(user, source_corpus)

    # Copy docs, annotations, folders, relationships, and metadata using async task
    return fork_corpus.si(
        corpus_clone.id,
        collected.document_ids,
        collected.label_set_id,
        collected.annotation_ids,
        collected.folder_ids,
        collected.relationship_ids,
        user.id,
        collected.metadata_column_ids,
        collected.metadata_datacell_ids,
    )

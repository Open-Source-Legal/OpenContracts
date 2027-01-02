"""Tools for generating markdown deep-links to OpenContracts entities."""

from opencontractserver.constants.truncation import MAX_LINK_TITLE_LENGTH
from opencontractserver.shared.services.base import BaseService
from opencontractserver.utils.frontend_paths import (
    document_in_corpus_path,
    with_query,
)
from opencontractserver.utils.text import truncate

from ._helpers import _db_sync_to_async, get_user_or_none


def _require_slug(entity, entity_label: str) -> str:
    if not entity.slug:
        raise ValueError(
            f"{entity_label} {entity.pk} has no slug and cannot generate a link."
        )
    return entity.slug


def _require_creator_slug(entity, entity_label: str) -> str:
    """Pull ``entity.creator.slug`` or raise with a precise diagnostic.

    The two failure modes — no creator at all vs. a creator without a
    populated slug — produce distinct error messages so log triage isn't
    misled when the creator FK is intact but the slug column is empty
    (e.g. for users predating the slug backfill migration).
    """
    if not entity.creator:
        raise ValueError(
            f"{entity_label} {entity.pk} has no creator and cannot generate a link."
        )
    if not entity.creator.slug:
        raise ValueError(
            f"{entity_label} {entity.pk} creator has no slug and cannot generate a link."
        )
    return entity.creator.slug


def _corpus_url(corpus) -> str:
    return f"/c/{_require_creator_slug(corpus, 'Corpus')}/{_require_slug(corpus, 'Corpus')}"


def _document_url(document, corpus) -> str:
    """The address in the selected readable corpus, or the standalone address.

    It names the creator of the document also in a corpus. The link can end up in a
    note or a message, where it has to open the same document for everyone.
    """
    slug = _require_slug(document, "Document")
    in_corpus = corpus and document_in_corpus_path(
        corpus_creator_slug=corpus.creator.slug,
        corpus_slug=corpus.slug,
        document_slug=slug,
        document_creator_slug=document.creator.slug,
    )
    return in_corpus or f"/d/{_require_creator_slug(document, 'Document')}/{slug}"


def create_markdown_link(
    entity_type: str,
    entity_id: int,
    user_id: int | None = None,
) -> str:
    """
    Create a markdown link for a given entity (annotation, corpus, document, or conversation/thread).

    This tool generates markdown-formatted links following OpenContracts URL routing patterns.
    The generated links can be used in notes, summaries, or agent responses to reference
    specific entities within the system.

    Args:
        entity_type: Type of entity - one of: "annotation", "corpus", "document", "conversation"
        entity_id: The primary key (ID) of the entity
        user_id: Who the link is for. Without one, only public entities can be
            linked. The link never names a corpus that this user cannot read.

    Returns:
        A markdown-formatted link string: [Entity Title](URL)

        Examples:
            - Annotation: [Annotation 123](/d/john/my-corpus/my-doc?by=jane&ann=123)
            - Corpus: [Legal Contracts](/c/john-doe/legal-contracts)
            - Document: [Contract.pdf](/d/john-doe/my-corpus/contract-pdf?by=jane)
            - Conversation: [Discussion about X](/c/john/corpus/discussions/thread-123)

    Raises:
        ValueError: If entity_type is invalid, the entity doesn't exist or is hidden
            from the user, or required slugs are missing
    """
    from opencontractserver.annotations.models import Annotation
    from opencontractserver.conversations.models import Conversation
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document
    from opencontractserver.documents.services import DocumentAddressService

    models = {
        "annotation": Annotation,
        "corpus": Corpus,
        "document": Document,
        "conversation": Conversation,
    }
    if entity_type not in models:
        raise ValueError(
            f"Invalid entity_type '{entity_type}'. Must be one of: {set(models)}"
        )

    user = get_user_or_none(user_id)
    entity = BaseService.get_or_none(models[entity_type], entity_id, user)
    if entity is None:
        raise ValueError(
            f"{entity_type.capitalize()} with id={entity_id} does not exist."
        )

    if entity_type == "annotation":
        if not entity.document:
            raise ValueError(
                f"Annotation {entity_id} has no associated document and cannot be linked."
            )
        title = truncate(
            entity.raw_text or f"Annotation {entity_id}",
            MAX_LINK_TITLE_LENGTH,
            suffix="...",
        )
        # Annotation READ includes its own corpus. A different filing of the
        # document (or any filing for a standalone annotation) loses that scope.
        if entity.corpus_id is not None:
            address = (
                entity.corpus_id,
                str(entity.document.slug),
                entity.document.creator.slug,
            )
            opened = DocumentAddressService.opened_by(user, [address])
            if opened.get(address) != entity.document:
                raise ValueError(
                    f"Annotation {entity_id} cannot be linked in its corpus."
                )
        url = with_query(_document_url(entity.document, entity.corpus), ann=entity_id)
    elif entity_type == "corpus":
        title = entity.title or f"Corpus {entity_id}"
        url = _corpus_url(entity)
    elif entity_type == "document":
        title = entity.title or f"Document {entity_id}"
        corpus = DocumentAddressService.corpuses_leading_to(user, [entity]).get(
            entity.pk
        )
        url = _document_url(entity, corpus)
    else:
        corpus = BaseService.get_or_none(
            Corpus, entity.chat_with_corpus_id, user, attempt=False
        )
        if corpus is None:
            raise ValueError(
                f"Conversation {entity_id} has no associated corpus and cannot generate a discussion link. "
                "Only corpus-scoped conversations can be linked."
            )
        title = entity.title or f"Discussion {entity_id}"
        url = f"{_corpus_url(corpus)}/discussions/{entity_id}"

    return f"[{title}]({url})"


async def acreate_markdown_link(
    entity_type: str,
    entity_id: int,
    user_id: int | None = None,
) -> str:
    """Async version of :func:`create_markdown_link`."""
    return await _db_sync_to_async(create_markdown_link)(
        entity_type, entity_id, user_id
    )

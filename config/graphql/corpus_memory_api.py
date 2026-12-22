"""GraphQL surface for reading, editing and auditing corpus memories.

Who may see and change what is decided by ``CorpusMemoryService``. No field here
names another user: "personal" is always the memory of whoever is asking.
"""

from datetime import datetime
from typing import TYPE_CHECKING, Annotated

import strawberry

from config.graphql.core.auth import require_authenticated
from config.graphql.ratelimits import get_user_tier_rate, graphql_ratelimit_dynamic
from opencontractserver.agents.services import CorpusMemoryService
from opencontractserver.utils.ids import from_global_id

if TYPE_CHECKING:
    from config.graphql.user_types import UserType


@strawberry.type(description="What agents remember about a corpus, as markdown.")
class CorpusMemory:
    content: str = strawberry.field(
        description="The text of the memory. Empty when nothing is recorded."
    )
    version: str = strawberry.field(
        description="Identifies this text. An edit sends it back and is refused if the memory has changed since."
    )
    can_edit: bool


@strawberry.type
class CorpusMemories:
    enabled: bool = strawberry.field(
        description="Whether agents on this corpus use and add to these memories."
    )
    shared: CorpusMemory = strawberry.field(
        description="The memory every agent on the corpus uses."
    )
    personal: CorpusMemory | None = strawberry.field(
        description="The private memory of the user asking. Null for visitors without an account."
    )


@strawberry.type(description="One recorded change to a corpus memory.")
class CorpusMemoryRevision:
    id: strawberry.ID
    author: (
        Annotated["UserType", strawberry.lazy("config.graphql.user_types")] | None
    ) = strawberry.field(
        description="The person the change is recorded against. Null if their account was deleted."
    )
    by_agent: bool = strawberry.field(
        description="Whether an agent wrote the change on the author's behalf."
    )
    created: datetime
    diff: str = strawberry.field(
        description="Unified diff without context: every line removed (-) and added (+)."
    )


@strawberry.type
class UpdateCorpusMemory:
    ok: bool
    message: str


def _corpus_pk(corpus_id: str) -> str:
    return from_global_id(corpus_id)[1]


def _memory(memory):
    return CorpusMemory(
        content=memory.content, version=memory.version, can_edit=memory.can_edit
    )


def _change(revision):
    return CorpusMemoryRevision(
        id=revision.pk,
        author=revision.author,
        by_agent=revision.by_agent,
        created=revision.created,
        diff=revision.diff,
    )


def q_corpus_memory(
    info: strawberry.Info, corpus_id: strawberry.ID
) -> CorpusMemories | None:
    shared, personal = (
        CorpusMemoryService.get_memory(
            info.context.user,
            _corpus_pk(corpus_id),
            personal=is_personal,
            request=info.context,
        )
        for is_personal in (False, True)
    )
    if shared is None:
        return None
    return CorpusMemories(
        enabled=shared.corpus.memory_enabled,
        shared=_memory(shared),
        personal=_memory(personal) if personal else None,
    )


def q_corpus_memory_history(
    info: strawberry.Info, corpus_id: strawberry.ID, personal: bool
) -> list[CorpusMemoryRevision]:
    return [
        _change(revision)
        for revision in CorpusMemoryService.list_history(
            info.context.user,
            _corpus_pk(corpus_id),
            personal=personal,
            request=info.context,
        )
    ]


@graphql_ratelimit_dynamic(get_rate=get_user_tier_rate("WRITE_LIGHT"), group="mutate")
def _write_gate(root, info):
    return None


def m_update_corpus_memory(
    info: strawberry.Info,
    corpus_id: strawberry.ID,
    personal: bool,
    content: str,
    base_version: str,
) -> UpdateCorpusMemory:
    require_authenticated(info)
    _write_gate(None, info)
    result = CorpusMemoryService.edit_memory(
        info.context.user,
        _corpus_pk(corpus_id),
        personal=personal,
        content=content,
        base_version=base_version,
        request=info.context,
    )
    return UpdateCorpusMemory(ok=result.ok, message=result.error or "Memory saved.")


QUERY_FIELDS = {
    "corpus_memory": strawberry.field(
        resolver=q_corpus_memory,
        description="The memories of a corpus that the user asking may read. Null if they cannot read the corpus.",
    ),
    "corpus_memory_history": strawberry.field(
        resolver=q_corpus_memory_history,
        description="The latest changes to a memory, newest first. Empty unless the user asking can edit it.",
    ),
}
MUTATION_FIELDS = {
    "update_corpus_memory": strawberry.field(
        resolver=m_update_corpus_memory,
        description="Replace what a memory says. Empty content clears it. The change is recorded in its history.",
    ),
}

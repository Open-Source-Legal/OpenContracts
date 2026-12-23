- **One rule now decides what any search may return**
  (`opencontractserver/shared/services/authorization/retrieval.py`, reached
  through `BaseService.filter_retrievable`). The annotation store, global
  search, the relationship store, block context and citation evidence each
  held their own copy; they had drifted apart. Leaks closed by the move:
  - A visitor's search in a public corpus returned annotations created by a
    private analysis or by an extract, because publishing a corpus flags every
    row public and the store trusted that flag alone
    (`llms/vector_stores/core_vector_stores.py::_build_base_queryset`).
  - A document-scoped search ignored the trash, ignored whether the document
    belonged to the named corpus, and returned a caller's own annotations from
    a corpus they could no longer read.
  - Global searches could return blocks supported only by trashed copies or
    by copies outside the result's corpus. Block context could expose hidden
    endpoint IDs.
- **Agent tool `create_markdown_link` resolved any ID.** A model could be asked
  for the title of any document, corpus or conversation, or the first 100
  characters of any annotation. Typed references (`entity_type` + `entity_id`)
  are now checked like every other model-supplied ID
  (`llms/tools/pydantic_ai_tools.py::_check_target_permissions`).
- **Agent note tools ignored who was asking.** `get_document_notes` and
  `search_document_notes` returned every note on a document, so a visitor
  chatting with a public document read unpublished notes, and a reader of a
  standalone document read notes from a corpus they could not open. The tools
  now take the acting user from the tool factory and read through
  `BaseService.filter_visible(Note, user)`
  (`llms/tools/core_tools/notes.py::_readable_notes`). Calling them with no
  user now means "a visitor"; nine existing tests were updated to pass one.
- **MCP `list_relationships` showed the text of hidden endpoints.** A readable
  relationship carried the text of an annotation from a private analysis.
  `RelationshipService.get_corpus_relationships` now returns endpoints through
  the same scope as the rows.
- **Search filter keys are a fixed list**
  (`CoreAnnotationVectorStore.METADATA_FILTERS`). Any other key was passed to
  the ORM as `<key>__icontains`, so `creator__email` turned a search into a
  yes/no probe of a related column.
- **Discussion search no longer matches removed messages**
  (`config/graphql/discover_queries.py`). A removed message keeps its text, so
  any reader of a thread could test for words a moderator took down.
- **An agent session can continue a conversation only where it belongs.** A
  resumed conversation must be unlocked and bound to the same document or
  corpus as the session
  (`llms/agents/core_agents.py::_aget_conversation_visible_to_user`).
  Document threads with a corpus binding require both to match. If the agent
  starts a replacement conversation, pinned replies and subsequent turns
  follow it.

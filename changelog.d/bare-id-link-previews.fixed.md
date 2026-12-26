- **Numbers are no longer decoded as relay IDs.** About one number of four digits in nine
  (`2504`) decodes into some other text. The queries for link previews of discussions and
  extracts (`config/graphql/og_metadata_queries.py`) then failed, and so did an import that
  names its corpus or folder by a number like `37063616`
  (`opencontractserver/document_imports/services.py`). Links made by the interface carry
  relay IDs and always worked. A preview for an ID that is neither is now empty instead of
  an error. `opencontractserver/utils/ids.py::primary_key` reads both forms. The agent and
  thread sockets, mentions of annotations and saving a chat message as a note had copies
  of their own.
- **The agent socket refuses an ID that it cannot read** with code 4003
  (`config/websocket/consumers/unified_agent_conversation.py`). It used to ignore it, so a
  malformed `conversation_id` started a new conversation, and a malformed `document_id`
  opened a chat about the whole corpus.

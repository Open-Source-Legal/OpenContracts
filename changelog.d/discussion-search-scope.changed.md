- **Message search reads the discussion rule instead of its own copy.**
  `llms/vector_stores/core_conversation_vector_stores.py` built message scope
  by hand as "messages in conversations the caller can see", four times over
  (sync and async, each with its own user lookup). Both discussion stores now
  start from `BaseService.filter_visible` through one helper (`_visible`) and
  one `_rows()` per store, so `searchMessages`, `searchConversations` and the
  agent's conversation search return what the discussion views list
  (`shared/services/authorization/discussions.py`). One result changes: a
  person now finds a message they wrote, or were granted individually, in a
  conversation they can no longer open, as the message listing already showed
  it. Private chats, removed messages and other people's rows are unaffected.
  Cost: searches scoped to a corpus or a thread are unchanged; the unscoped
  search becomes an exact scan (about 11 ms to 45 ms at 50,000 messages) and
  returns every row asked for, where the approximate index followed by the
  permission filter returned 24 to 40 of 50
  (`docs/test_scripts/message_search_query_cost.md`).
  `shared/architecture_audit.py::inline_retrieval_rules` now rejects
  `Conversation.objects` and `ChatMessage.objects` in the store package.
  Covered by `DiscussionSearchFindsWhatDiscussionsList` in
  `tests/permissioning/test_retrieval_isolation.py`. The stores'
  `exclude_deleted` argument is documented as having no effect: the default
  manager has always hidden removed rows.

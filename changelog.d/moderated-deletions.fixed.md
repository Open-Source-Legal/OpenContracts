- **Deleting someone else's thread or message leaves a moderation record.**
  `deleteConversation` and `deleteMessage` (`config/graphql/conversation_mutations.py`)
  set `deleted_at` themselves, so a corpus owner or moderator who used them left no
  `ModerationAction`, the author was not notified, and the deletion could not be
  rolled back. Both now go through the new `ConversationService.delete`, which records
  the deletion unless authors take back their own work.
- **A moderation action and its record are saved together**
  (`conversations/models.py::record_moderation`). If the record could not be written,
  the thread or message was locked, pinned, deleted or restored all the same. Of two
  people who delete the same thing at once, only the first is recorded.
- **`rollbackModerationAction` only undoes the latest action of its kind** on a thread
  or message (`ConversationService.roll_back`). An old record could bring back a message
  that its author had deleted since. Whoever started a thread can no longer use it to
  bring back a message of their own that someone else removed, unless they also own or
  moderate what the thread is about.
- **MCP `list_threads` no longer counts deleted messages** in `message_count`
  (`mcp/tools.py`).
- **A notification that cannot be saved no longer undoes what it is about.** The
  handlers in `notifications/signals.py` catch the error, but inside a transaction it
  still rolled back the moderation or the message, and the caller reported success.
  Each notification now has a savepoint of its own.

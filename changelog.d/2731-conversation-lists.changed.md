- **Conversation and notification lists stop querying per row (#2731).** Messages
  are counted with one grouped query over the visible messages
  (`config/graphql/core/relay.py::related_count_for_page`), votes are loaded
  once per page, and a notification's message and conversation go through the
  batched foreign-key lookup instead of a permission query each. A page of 20
  conversations takes 13 queries instead of 89, and 20 notifications 5 instead
  of 43.
